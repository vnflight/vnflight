"""Build an offline selection gallery from owned motion captures. No agent delivery."""
import argparse
import base64
import hashlib
import html
import json
from pathlib import Path

from PIL import Image
from visual_motion.selection import select_frames


def build(source, output, spacing=.5, max_image_bytes=None):
    output.mkdir(parents=True, exist_ok=False)
    sections, reports = [], {}
    for folder in sorted((source/'owned/motion').iterdir()):
        capture=json.loads((folder/'capture.json').read_text())
        trace=json.loads((folder/'runtime.json').read_text())
        keys={}
        for sample in capture['samples']:
            if sample['status']!='written': continue
            if Path(sample['file']).name != sample['file']:
                raise ValueError('Capture filename must be local to its segment')
            path=folder/sample['file']
            sample['stored_bytes']=path.stat().st_size
            with Image.open(path) as im:
                digest=hashlib.sha256(str(im.size).encode('ascii'))
                digest.update(im.convert('RGBA').tobytes())
                keys[sample['sequence']]=digest.hexdigest()
        report=select_frames(capture,trace,keys,spacing,max_image_bytes)
        reports[folder.name]=report
        title='%s: %s / %s frames' % (folder.name,len(report['frames']),report.get('source_frames',0))
        items=[]
        for frame in report['frames']:
            payload=base64.b64encode((folder/frame['file']).read_bytes()).decode('ascii')
            label='%.3f s — %s' % (frame['at'],', '.join(frame['reasons']))
            items.append('<figure><button type="button" class="enlarge" aria-label="Enlarge frame"><img alt="Captured frame" src="data:image/png;base64,%s"></button><figcaption>%s</figcaption></figure>' % (payload,html.escape(label)))
        detail={k:report.get(k) for k in ('kind','loop','boundary','scene_completion','missing','capture_losses')}
        sections.append('<section><h2>%s</h2><p>%s deferred by image-byte budget.</p><details><summary>Evidence</summary><pre>%s</pre></details><div class="frames">%s</div></section>' %
                        (html.escape(title),len(report['deferred']),html.escape(json.dumps(detail,indent=2)),''.join(items)))
    (output/'selection.json').write_text(json.dumps(reports,indent=2),encoding='utf-8')
    page='''<!doctype html><meta charset="utf-8"><title>Motion selection experiment</title>
<style>body{background:#171b22;color:#eee;font:16px system-ui;margin:24px}section{margin:32px 0} .frames{display:flex;flex-wrap:wrap;gap:16px}figure{margin:0;width:320px}img{width:320px}figcaption{font-size:13px;max-width:320px}pre{white-space:pre-wrap}.enlarge{padding:0;border:0;background:none;cursor:zoom-in}dialog{background:#171b22;color:#eee;max-width:95vw}dialog img{width:auto;max-width:90vw;max-height:80vh}dialog::backdrop{background:#000b}</style>
<h1>Selected motion frames</h1><p>Owned capture evidence. These images were not delivered to an agent. Times are actual capture times; gaps are not continuous playback. Click a frame to enlarge.</p>'''+''.join(sections)+'''
<dialog id="preview" aria-label="Enlarged capture"><form method="dialog"><button>Close</button></form><img alt="Enlarged captured frame"><p></p></dialog>
<script>
const preview = document.getElementById('preview');
document.querySelectorAll('.enlarge').forEach(button => button.addEventListener('click', () => {
  preview.querySelector('img').src = button.querySelector('img').src;
  preview.querySelector('p').textContent = button.parentElement.querySelector('figcaption').textContent;
  preview.showModal();
}));
</script>'''
    (output/'selection.html').write_text(page,encoding='utf-8')
    return reports


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input',type=Path,required=True,help='Native run engine folder')
    parser.add_argument('--output',type=Path,required=True,help='New output folder')
    parser.add_argument('--spacing-seconds',type=float,default=.5)
    parser.add_argument('--max-image-bytes',type=int)
    args=parser.parse_args()
    reports=build(args.input,args.output,args.spacing_seconds,args.max_image_bytes)
    print(json.dumps({k:dict(kind=v['kind'],selected=len(v['frames']),source=v.get('source_frames'),deferred=len(v['deferred'])) for k,v in reports.items()},indent=2))
