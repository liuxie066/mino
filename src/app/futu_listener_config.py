"""Listener-only configuration; never changes the legacy profile fingerprint."""
from src import config


def listener_config():
    mode = config.get('futu.listener.mode', 'off')
    if mode not in ('off', 'observe', 'active'):
        raise ValueError('futu.listener.mode must be off, observe or active')
    if mode == 'off':
        return mode, {}
    profiles = config.get('futu.profiles', {})
    if not isinstance(profiles, dict):
        raise ValueError('futu.profiles must be a mapping')
    mappings, endpoints, identities = {}, set(), set()
    for account, raw in profiles.items():
        if not isinstance(raw, dict):
            raise ValueError('listener profile must be a mapping')
        enabled = raw.get('realtime_listener_enabled', True)
        if type(enabled) is not bool:
            raise ValueError('realtime_listener_enabled must be boolean')
        if not enabled:
            continue
        profile = config.get_futu_profile(account)
        host = profile['host'].lower()
        endpoint = ('loopback' if host in ('localhost', '127.0.0.1', '::1') else host, profile['port'])
        identity = profile['acc_id']
        if profile['trd_env'] != 'REAL' or endpoint in endpoints or identity in identities:
            raise ValueError('listener requires unique endpoints and REAL account identities')
        endpoints.add(endpoint)
        identities.add(identity)
        mappings[account] = profile | {'mapping': config._futu_profile_fingerprint(profile)}
    return mode, mappings
