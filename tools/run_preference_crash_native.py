"""Kill/remove-shim/relaunch acceptance in wholly private owned SDK projects."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from native_differential.processes import cleanup, ProcessLedger
from native_differential.renderer import engine_environment, record_renderer, requested_renderer

CORE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(CORE/'src'))

def run(root, engine, developer=False):
    game=root/'owned'/'game'
    game.mkdir(parents=True,exist_ok=False)
    shutil.copyfile(CORE/'tools/fixtures/preference_crash.rpy', game/'script.rpy')
    env=engine_environment(engine, {k:v for k,v in os.environ.items() if not k.startswith('VNFLIGHT_')})
    env.update(VNFLIGHT_ENABLED='0',VNF_PREF_ROOT=str(root), RENPY_MULTIPERSISTENT=str(root/'mp'),
               RENPY_PATH_TO_SAVES=str(root/'save-container'), VNFLIGHT_DATA_DIR=str(root/'data'))
    env['VNF_PREF_DEVELOPER'] = '1' if developer else '0'
    env['VNF_PREF_RENDERER_PROBE'] = '1' if requested_renderer(engine) else '0'
    for key in ('APPDATA','LOCALAPPDATA','TEMP','TMP'):
        dest=root/key
        dest.mkdir()
        env[key]=str(dest)
    results={'developer':developer, 'engine_executable':engine['executable']}
    ledger=ProcessLedger(results)
    try:
        for phase,mark in [('baseline','baseline'),('crash','after-persist-live'),('without-shim','without-shim'),('again','again')]:
            if phase=='crash': shutil.copyfile(CORE/'vnflight.rpy',game/'vnflight.rpy')
            if phase=='without-shim':
                for name in ('vnflight.rpy','vnflight.rpyc'):
                    path=game/name
                    if path.exists(): path.unlink()
            env['VNF_PREF_PHASE']=phase
            with (root/(phase+'.log')).open('w') as log:
                proc=ledger.spawn([engine['executable'],str(game.parent),'--savedir',str(root/'private-saves')],
                                      cwd=game.parent,env=env,stdout=log,stderr=subprocess.STDOUT)
                deadline=time.monotonic()+45
                while not (root/(mark+'.json')).exists() and time.monotonic()<deadline:
                    if (game.parent/'traceback.txt').exists() or (game.parent/'errors.txt').exists():
                        raise RuntimeError('Owned preference fixture failed: '+str(game.parent))
                    time.sleep(.2)
                assert (root/(mark+'.json')).exists(), phase
                proc.wait(timeout=15)
                ledger.job.wait_empty(timeout=15)
                results[phase]=json.loads((root/(mark+'.json')).read_text())
                record_renderer(engine, results, root/(phase+'.renderer.json'), phase)
        assert results['crash']==dict(afm_enable=True,afm_time=6,text_cps=41),results
        for phase in ('without-shim','again'):
            assert results[phase]==dict(afm_enable=False,afm_time=0,text_cps=41),results
        results['passed']=True
    except BaseException as exc:
        results.update(passed=False, error=repr(exc))
        raise
    finally:
        results['cleanup']=ledger.finish()
        try:
            results['process_census']=cleanup(game.parent)
            runtime=Path(engine['executable']).resolve().parent
            residual=[row for row in results['process_census']['path_matches'] if row.get('executable')
                      and Path(row['executable']).resolve().is_relative_to(runtime)]
            if residual:
                results['cleanup'].update(owned_process_cleanup_verified=False, untracked_runtime_processes=residual)
        except Exception as exc:
            results['cleanup'].update(owned_process_cleanup_verified=False, error=repr(exc))
        if not results['cleanup']['owned_process_cleanup_verified']:
            results['passed']=False
        (root/'summary.json').write_text(json.dumps(results,indent=2),encoding='utf-8')
    return results

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--engines',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    args=p.parse_args(); results={}
    for name,engine in json.loads(args.engines.read_text(encoding='utf-8-sig')).items():
        root=args.output/name;root.mkdir(parents=True,exist_ok=False)
        results[name]=run(root,engine)
        (args.output/'summary.json').write_text(json.dumps(results,indent=2),encoding='utf-8')
        print(name,'passed',flush=True)
