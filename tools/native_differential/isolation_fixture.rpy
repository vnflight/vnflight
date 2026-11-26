# Runs before the shim can redirect any game state. Only an owned marker store.
init -10000 python:
    import os as nd_mp_os
    import json as nd_mp_json
    nd_mp = renpy.persistent.MultiPersistent('vnflight-owned-isolation')
    nd_mp.count = (nd_mp.count or 0) + 1
    nd_mp.save()
    nd_mp_filename = nd_mp._filename
    with open(nd_probe_root + '/multipersistent-evidence.json', 'w') as nd_mp_stream:
        nd_mp_json.dump(dict(filename=nd_mp_filename, count=nd_mp.count,
            isolated=nd_mp_os.path.normcase(nd_mp_os.path.dirname(nd_mp_filename)) !=
                nd_mp_os.path.normcase(nd_mp_os.path.join(nd_probe_root, 'player-multipersistent')),
            exists=nd_mp_os.path.isfile(nd_mp_filename)), nd_mp_stream)

screen nd_mp_probe():
    key 'K_g' action Return('isolation_done')
    textbutton 'Finish isolation probe' pos (100,100) action Return('isolation_done')
