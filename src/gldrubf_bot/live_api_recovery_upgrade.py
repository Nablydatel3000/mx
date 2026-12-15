"""Explicit offline fingerprint transition from cd95ed6. No automatic state adoption."""
import argparse
import json
from pathlib import Path
from . import live_recovery_upgrade as base
from .live_storage import require_space

ACK='OFFLINE_LIVE_API_RECOVERY_UPGRADE'
SOURCE_SOFTWARE={'api.py': '22edc672ffdf8ef542d68fca304aa94d5ccdf5f5b3fd879d43b2a420783e27ad',
 'autonomous.py': 'e242ddd5ebdb201bd314441a4d7b5e0c385df2584070fc482d25d3416ce9dacd',
 'history.py': '3b4599fdf6fa7d1d960fc43d85244b9a3546b1b8fe01719a8e6aca0631e7e2f3',
 'live.py': '511b196bf35e084d8a3b9056f1e831fe0110906de56d8bac63ae2bebf7f06c9c',
 'live_api.py': '0bb96116f6e656f5af472d83c645edce4b4c96a24371c0e82cba7f98a5fa438d',
 'live_errors.py': '459e34519030438b8b39c6016d4f98df516e2c4520463aaa0df36caba98fb7dd',
 'live_lifecycle.py': 'cbc93fad9af0348a793e4368533488dbf26c1460f00fcf20da569fcb70601d69',
 'live_market.py': 'a82e3f29e8050a2db663caac534c50a36247e4c2779699ea7acbc981d612143e',
 'live_recovery.py': '5bc78be4338aa14dfc6273fdcf9b7603bf95bca95fc0de0539edda9c8f69e316',
 'live_storage.py': '867c4215c2d915065cf79f9dd063b3e7ddecaa829b8c924d167d9c92dcbfec39',
 'live_store.py': '1429cf31f775ba36c7e026fbcad63218c9316e271204b9fffbea24b9b78bbad8',
 'live_watchdog.py': 'dfaea878d8453f599dd6e9479dbc44f3b78e0d066e82d98f2d1d5db751cd9b80',
 'locking.py': 'eded44812b11cba29f6bb70901c97d540d802cf246c04249ed2e927e3b7932a9',
 'strategy.py': '87b9ed31e8d7ecb69aa79e4255fb75962d928e63f3513f630c01477696d26313'}


def upgrade(config,state,*,apply=False,acknowledge=None,rollback_backup=None):
    if apply and acknowledge!=ACK:raise ValueError('Explicit API recovery upgrade acknowledgement required')
    require_space(state)
    return base.upgrade(config,state,apply=apply,acknowledge=base.ACK if apply else None,
        rollback_backup=rollback_backup,source_software=SOURCE_SOFTWARE,
        changed_files=('live.py','live_recovery.py','live_lifecycle.py'),backup_directory='reboot-upgrades',
        extra_files=('process-state.json','process-stop-request.json','process-supervisor-exit.json'))


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config',type=Path,default=Path('/etc/gldrubf-live/config.json'))
    p.add_argument('--state',type=Path,default=Path('/var/lib/gldrubf-live'))
    p.add_argument('--apply',action='store_true');p.add_argument('--acknowledge');p.add_argument('--rollback-backup',type=Path)
    a=p.parse_args(argv)
    try:
        print(json.dumps(upgrade(a.config,a.state,apply=a.apply,acknowledge=a.acknowledge,rollback_backup=a.rollback_backup)));return 0
    except Exception:
        print(json.dumps(dict(category='api_recovery_upgrade_refused',halt_not_cleared=True)));return 78


if __name__=='__main__':raise SystemExit(main())
