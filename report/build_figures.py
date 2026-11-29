"""Build report figures from the bundled experiment, without a server or inference.

From the repository root:
    python -m pip install matplotlib
    python report/build_figures.py

Reads the frozen database/ZIP snapshot and Q&A CSV, never the live database.
Writes vector PDFs, PNG previews, and figure-metrics.json under report/figures/.
"""

import csv
import gzip
import json
import math
import re
import statistics as st
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path
from zipfile import ZipFile

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.patches import FancyBboxPatch
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OUT = Path(__file__).resolve().parent / 'figures'
MODELS = ['1.5B', '7B', '14B', 'openai']
LABELS = ['1.5B', '7B', '14B', 'OpenAI']
COLORS = ['#9a658b', '#b47b24', '#287f83', '#287bb5']
LECTURE_COLORS = ['#277da1', '#d97706', '#7b52ab', '#36825a', '#be4773',
                  '#737b24', '#a15b32', '#4269bc', '#008880', '#9c478d']
MODES = ['plain', 'rag', 'graph_only', 'graph']
MODE_LABELS = ['Model\nonly', 'RAG', 'Graph\nonly', 'RAG +\ngraph']
plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 9,
                     'axes.titlesize': 10, 'axes.labelsize': 9,
                     'xtick.labelsize': 9, 'ytick.labelsize': 9,
                     'pdf.fonttype': 42, 'ps.fonttype': 42,
                     'axes.spines.top': False, 'axes.spines.right': False})


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def words(text):
    # Same word-count rules as study_desk/web/app.js.
    text = text.split('<!-- ocw-attribution -->')[0]
    text = re.sub(r'^Lecture reference:.*$', '', text, flags=re.M)
    text = re.sub(r'^```.*$', '', text, flags=re.M)
    text = re.sub(r'!\[.*?\]\(.*?\)', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
    return sum(any(c.isalnum() for c in w) for w in text.split())


def save(fig, name):
    fig.savefig(OUT / f'{name}.pdf', bbox_inches='tight', pad_inches=.06)
    fig.savefig(OUT / f'{name}.png', dpi=220, bbox_inches='tight', pad_inches=.06)
    plt.close(fig)


def load_data():
    bundle = ROOT / 'evaluation/dataset'
    db = json.loads(gzip.decompress((bundle / 'database.json.gz').read_bytes()))
    tables = {key: value['rows'] for key, value in db.items()}
    cohort = read_json(ROOT / 'study_desk/web/data/comparison-cohort.json')
    video_ids = {v['url']: v['id'] for v in tables['video_intake']}
    transcripts = {r['video_id']: r['transcript_path'] for r in tables['video_processing']}
    history = {(r['video_id'], r['model'], r['run_number']): r['data']
               for r in tables['study_run_history']}
    guides = []
    failure_types = Counter()
    with ExitStack() as stack:
        archives = [stack.enter_context(ZipFile(p)) for p in sorted(bundle.glob('artifacts-*.zip'))]
        members = {}
        for archive in archives:
            for name in archive.namelist():
                if name in members:
                    raise ValueError(f'Duplicate archived path: {name}')
                members[name] = archive

        def text_at(path):
            name = path.removeprefix('@study-desk-data/')
            return members[name].read(name).decode('utf-8-sig')

        manifest = json.loads(text_at('@study-desk-data/experiments/qa-full-v1/manifest.json'))
        for attempt in manifest['attempts']:
            if attempt['status'] == 'error':
                error = attempt.get('error', '')
                if 'token limit' in error:
                    failure_types['output token limit'] += 1
                elif 'Access is denied' in error:
                    failure_types['file-write access error'] += 1
                elif 'OpenAI response incomplete' in error:
                    failure_types['incomplete API response'] += 1
                else:
                    failure_types[error] += 1
        for lecture in cohort:
            vid = video_ids[lecture['url']]
            transcript_words = words(text_at(transcripts[vid]))
            assert transcript_words > 0
            for model in MODELS:
                for number in lecture['runs'][model]:
                    run = history[vid, model, number]
                    count = words(text_at(run['output'])) if run['status'] == 'complete' else None
                    guides.append(dict(video=vid, model=model, run=number,
                                       status=run['status'], seconds=run.get('elapsed'),
                                       words=count, transcript_words=transcript_words,
                                       ratio=100 * count / transcript_words if count is not None else None,
                                       cost=run.get('estimated_cost_usd'),
                                       detail=run.get('detail', '')))
    assert len(guides) == 200 and all(sum(r['model'] == m for r in guides) == 50 for m in MODELS)

    graphs = {}
    for model in MODELS:
        build = max((r for r in tables['graph_build'] if r['model'] == model
                     and r['data']['status'] == 'complete'), key=lambda r: r['id'])
        bid = build['id']
        concepts = [r for r in tables['concept'] if r['build_id'] == bid and not r['merged_into_id']]
        ids = {c['id'] for c in concepts}
        edges = [r for r in tables['concept_edge'] if r['build_id'] == bid
                 and r['source_id'] in ids and r['target_id'] in ids]
        claims = {r['id']: r for r in tables['graph_claim'] if r['build_id'] == bid}
        membership = defaultdict(Counter)
        for r in tables['claim_concept']:
            if r['build_id'] == bid:
                membership[r['concept_id']][claims[r['claim_id']]['video_id']] += 1
        linked = {c for e in edges for c in (e['source_id'], e['target_id'])}
        cross = sum(bool(membership[e['source_id']]) and bool(membership[e['target_id']])
                    and set(membership[e['source_id']]).isdisjoint(membership[e['target_id']])
                    for e in edges)
        primary = {c['id']: min(membership[c['id']], key=lambda v: (-membership[c['id']][v], v))
                   if membership[c['id']] else None for c in concepts}
        graphs[model] = dict(concepts=concepts, edges=edges, membership=membership,
                             primary=primary, build=build, cross=cross,
                             isolated=len(ids - linked), starting=sum(r['build_id'] == bid for r in tables['concept']))

    with (ROOT / 'evaluation/results/qa-attempts.csv').open(encoding='utf-8', newline='') as f:
        qa = list(csv.DictReader(f))
    assert len(qa) == 1920
    assert len({(r['question_id'], r['model'], r['mode']) for r in qa}) == 1920
    assert all(r['status'] in ('complete', 'error') for r in qa)
    assert sum(failure_types.values()) == sum(r['status']=='error' for r in qa)
    return guides, graphs, qa, failure_types


def pipeline():
    fig, ax = plt.subplots(figsize=(6.5, 3.25))
    ax.set(xlim=(0, 10), ylim=(0, 4.4))
    ax.axis('off')

    def box(x, y, label, width=1.3, height=.62, color='#edf2f7'):
        ax.add_patch(FancyBboxPatch((x-width/2, y-height/2), width, height,
                                   boxstyle='round,pad=0.04', lw=.8, ec='#63758a', fc=color))
        ax.text(x, y, label, ha='center', va='center', fontsize=7.4 if label=='Consolidate' else 8.5)

    def arrow(a, b, via=None):
        points = [a] + (via or []) + [b]
        for start, end in zip(points[:-2], points[1:-1]):
            ax.plot([start[0], end[0]], [start[1], end[1]], color='#52667c', lw=1)
        ax.annotate('', xy=points[-1], xytext=points[-2],
                    arrowprops=dict(arrowstyle='->', lw=1, color='#52667c'))

    xs = [.8, 2.45, 4.1, 5.75, 7.4, 9.1]
    for x, label in zip(xs, ['Saved\ncaptions', 'Extract', 'Consolidate', 'Review', 'Format', 'Study\nguide']):
        box(x, 3.8, label, width=1.3, color='#edf2f7')
    for a, b in zip(xs[:-1], xs[1:]):
        arrow((a+.69,3.8),(b-.69,3.8))
    box(2.45, 2.35, 'Concept\ngraph', color='#e3f1ec')
    box(4.65, 2.35, 'Graph\nretrieval', color='#e3f1ec')
    box(2.45, .95, 'Transcript\nindex', color='#fff0d8')
    box(4.65, .95, 'Transcript\nretrieval', color='#fff0d8')
    box(7, 1.65, 'Selected\npassages', color='#f2ecf7')
    box(9.1, 1.65, 'Answer +\nsource\nlinks', height=.9, color='#edf2f7')
    arrow((2.45,3.45),(2.45,2.7))
    arrow((.8,3.45),(1.76,.95), via=[(.8,.95)])
    arrow((3.14,2.35),(3.96,2.35))
    arrow((3.14,.95),(3.96,.95))
    arrow((5.34,2.35),(6.31,1.85))
    arrow((5.34,.95),(6.31,1.45))
    arrow((7.69,1.65),(8.41,1.65))
    ax.text(7, 2.65, 'Choose transcript, graph,\nor combined retrieval', ha='center', va='center', fontsize=8.5)
    ax.text(5, .25, 'Question supplied in every mode; model-only skips retrieval.',
            ha='center', fontsize=8.2)
    save(fig, '01-pipeline')


def guide_plot(guides):
    fig, axes = plt.subplots(1, 2, figsize=(6.5, 3.25))
    for i, model in enumerate(MODELS):
        done = [r for r in guides if r['model'] == model and r['status'] == 'complete']
        per_video = defaultdict(list)
        for r in done:
            per_video[r['video']].append(r)
        means = []
        for vid, rows in sorted(per_video.items()):
            x = i + (vid-5.5)*.052
            times = [r['seconds']/60 for r in rows]
            means.append(st.mean(times))
            axes[0].plot([x,x], [min(times),max(times)], color=COLORS[i], lw=.8, alpha=.65)
            axes[0].scatter([x]*len(times), times, s=10, facecolors='white', edgecolors=COLORS[i], linewidths=.6, zorder=3)
        axes[0].scatter(i, st.mean(means), marker='D', c='#172536', s=24, zorder=4)
        ratios = [r['ratio'] for r in done]
        jitter = [((r['video']-5.5)*.05 + (r['run']%5-2)*.007) for r in done]
        axes[1].scatter(np.array(jitter)+i, ratios, s=12, c=COLORS[i], alpha=.65, linewidths=0)
        axes[1].scatter(i, st.mean(ratios), marker='D', c='#172536', s=24, zorder=4)
    axes[0].set_title('A  Guide generation time', loc='left', fontweight='bold')
    axes[1].set_title('B  Guide / transcript length', loc='left', fontweight='bold')
    axes[0].set_ylabel('Minutes per completed guide')
    axes[1].set_ylabel('Guide words / transcript words (%)')
    for ax in axes:
        ax.set_xticks(range(4), [f'{l}\n{sum(r["model"]==m and r["status"]=="complete" for r in guides)}/50'
                                     for l,m in zip(LABELS,MODELS)], fontsize=8)
        ax.set_xlim(-.5,3.5)
        ax.set_ylim(bottom=0)
        ax.grid(axis='y', alpha=.2)
        ax.set_axisbelow(True)
    fig.text(.52,.02,'Counts below each system: completed / attempted guides',ha='center',fontsize=8)
    fig.subplots_adjust(left=.095, right=.985, bottom=.23, top=.88, wspace=.4)
    save(fig, '02-guide-comparison')


def graph_plot(graphs):
    fig, axes = plt.subplots(2, 2, figsize=(6.5, 5.3))
    for ax, model, label in zip(axes.flat, MODELS, LABELS):
        g = graphs[model]
        pos = {}
        for vid in range(1,11):
            angle = 2*math.pi*(vid-1)/10 + math.pi/2
            cx, cy = 118*math.cos(angle), 118*math.sin(angle)
            ax.text(174*math.cos(angle),174*math.sin(angle),f'V{vid}',
                    color=LECTURE_COLORS[vid-1],ha='center',va='center', fontsize=9)
            nodes = sorted((c for c in g['concepts'] if g['primary'][c['id']] == vid),
                           key=lambda c:(c['label'].casefold(),c['id']))
            for j,c in enumerate(nodes):
                rad = 0 if len(nodes)==1 else 32*math.sqrt((j+.5)/len(nodes))
                pos[c['id']] = (cx+rad*math.cos(j*2.399963), cy+rad*math.sin(j*2.399963))
        unknown = [c for c in g['concepts'] if c['id'] not in pos]
        for j,c in enumerate(unknown):
            pos[c['id']] = (20*math.cos(j*2*math.pi/len(unknown)),20*math.sin(j*2*math.pi/len(unknown)))
        ax.add_collection(LineCollection([(pos[e['source_id']],pos[e['target_id']]) for e in g['edges']],
                                         colors='#647789',linewidths=.5,alpha=.3,zorder=1))
        for c in g['concepts']:
            vid = g['primary'][c['id']]
            ax.scatter(*pos[c['id']],s=12,c=LECTURE_COLORS[vid-1] if vid else '#777777',
                       edgecolors='#172536' if len(g['membership'][c['id']])>1 else 'white',
                       linewidths=.35,zorder=2)
        ax.set(xlim=(-193,193),ylim=(-193,193),aspect='equal')
        ax.axis('off')
        ax.set_title(label, fontweight='bold', pad=3)
        ax.text(.5,-.075,f'{len(g["concepts"])} concepts | {len(g["edges"])} relationships',
                transform=ax.transAxes,ha='center',fontsize=9)
    names = ['Python introduction','AI introduction','Depth-first / hill climbing / beam',
             'Optimal search / A*','Game search','Nearest neighbors',
             'Identification trees','Neural nets','Deep neural nets','Support vector machines']
    for i,name in enumerate(names):
        col,row = divmod(i,5)
        fig.text(.045+col*.49,.15-row*.029,f'V{i+1}  {name}',color=LECTURE_COLORS[i],fontsize=8.5)
    fig.subplots_adjust(left=.025,right=.975,top=.94,bottom=.235,hspace=.24,wspace=.12)
    save(fig, '03-graph-comparison')


def qa_stats(qa):
    out = {}
    for model in MODELS:
        for mode in MODES+['all']:
            rows = [r for r in qa if r['model']==model and (mode=='all' or r['mode']==mode)]
            complete = [r for r in rows if r['status']=='complete']
            times = [float(r['elapsed']) for r in complete if r['elapsed']]
            failed = len(rows)-len(complete)
            out[f'{model}/{mode}'] = dict(attempts=len(rows),completed=len(complete),failed=failed,
                failure_percent=100*failed/len(rows),median_seconds=st.median(times),
                estimated_api_cost_usd=sum(float(r['estimated_cost_usd']) for r in rows if r['estimated_cost_usd']))
    # Independently reproduce and check the committed summary table.
    with (ROOT/'evaluation/results/qa-summary.csv').open(encoding='utf-8',newline='') as f:
        for r in csv.DictReader(f):
            actual = out[f'{r["model"]}/{r["mode"]}']
            assert actual['completed']==int(r['completed']) and actual['failed']==int(r['failed'])
            assert abs(actual['median_seconds']-float(r['median_completed_seconds'])) <= .00051
    return out


def qa_plot(stats):
    times = np.array([[stats[f'{m}/{mode}']['median_seconds'] for mode in MODES] for m in MODELS])
    failures = np.array([[stats[f'{m}/{mode}']['failure_percent'] for mode in MODES] for m in MODELS])
    fig, axes = plt.subplots(1,2,figsize=(6.5,3.0))
    for index,(ax,values,cmap,title) in enumerate(zip(axes,[times,failures],['Blues','Oranges'],
            ['A  Median answer time (seconds)','B  Failed attempts (%)'])):
        vmax = 25 if index==0 else 10
        ax.imshow(values,cmap=cmap,vmin=0,vmax=vmax,aspect='auto')
        ax.set_xticks(range(4),MODE_LABELS,fontsize=8.5)
        ax.set_yticks(range(4),LABELS)
        ax.tick_params(length=0)
        ax.set_title(title,loc='left',fontweight='bold',fontsize=9.5,pad=10)
        for i,m in enumerate(MODELS):
            for j,mode in enumerate(MODES):
                s=stats[f'{m}/{mode}']
                text = f'{values[i,j]:.3f}' if index==0 else f'{values[i,j]:.1f}%\n{s["failed"]}/120'
                ax.text(j,i,text,ha='center',va='center',fontsize=9,
                        color='white' if values[i,j]/vmax>.63 else '#172536')
        ax.set_xticks(np.arange(-.5,4,1),minor=True)
        ax.set_yticks(np.arange(-.5,4,1),minor=True)
        ax.grid(which='minor',color='white',linewidth=2)
        ax.tick_params(which='minor',length=0)
        for spine in ax.spines.values(): spine.set_visible(False)
    fig.subplots_adjust(left=.095,right=.99,bottom=.19,top=.86,wspace=.35)
    save(fig,'04-qa-comparison')


def main():
    OUT.mkdir(exist_ok=True)
    guides,graphs,qa,failure_types=load_data()
    stats=qa_stats(qa)
    summary={'definitions': {
        'guide_time':'Mean completed-run time per lecture, averaged equally over lectures.',
        'guide_ratio':'Mean individual completed-guide / transcript word-count percentages; app word-count rules.',
        'relationships':'Saved edge records with both endpoints active, matching the application comparison.',
        'cross_lecture_relationships':'Edges whose endpoint concepts share no source lecture.',
        'qa_time':'Median elapsed seconds of completed attempts.'},'guides':{},'graphs':{},'qa':stats,
        'qa_failure_types':dict(failure_types)}
    for m in MODELS:
        rows=[r for r in guides if r['model']==m]
        complete=[r for r in rows if r['status']=='complete']
        grouped=defaultdict(list)
        for r in complete: grouped[r['video']].append(r['seconds'])
        summary['guides'][m]=dict(attempts=len(rows),completed=len(complete),failed=len(rows)-len(complete),
            lecture_weighted_mean_minutes=st.mean(st.mean(v)/60 for v in grouped.values()),
            mean_length_percent=st.mean(r['ratio'] for r in complete),
            min_seconds=min(r['seconds'] for r in complete),max_seconds=max(r['seconds'] for r in complete),
            estimated_api_cost_usd=sum(r['cost'] for r in rows if r['cost'] is not None),
            missing_api_cost=sum(r['cost'] is None for r in rows) if m=='openai' else 0,
            failures=[dict(video=r['video'],run=r['run'],detail=r['detail']) for r in rows if r['status']!='complete'])
        g=graphs[m]
        summary['graphs'][m]=dict(build=g['build']['id'],concepts=len(g['concepts']),
            starting_concepts=g['starting'],relationships=len(g['edges']),
            cross_lecture_relationships=g['cross'],isolated_concepts=g['isolated'],
            elapsed_seconds=g['build']['data']['elapsed'])
    (OUT/'figure-metrics.json').write_text(json.dumps(summary,indent=2)+'\n',encoding='utf-8')
    pipeline();guide_plot(guides);graph_plot(graphs);qa_plot(stats)
    print(f'Wrote four PDF/PNG figures and their metrics to {OUT}')


if __name__=='__main__':
    main()
