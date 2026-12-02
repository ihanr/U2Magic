"""Shared validation for WebUI and worker map-qB rules (no network or file I/O)."""
import math

RULE_DEFAULTS = dict(interval=86400, torrent_num=5, max_seeder_num=5,
                     hours=24, min_rm_hr=0.0, **{'233_all': True})


def map_rule_defaults(config):
    return normalize_map_rules({key: config.get('MAGIC_ALL_' + key.upper(), value)
                               for key, value in RULE_DEFAULTS.items()})


def normalize_map_rules(rules, defaults=None):
    if not isinstance(rules, dict):
        raise ValueError('地图炮规则必须是对象')
    values = {**(defaults or RULE_DEFAULTS), **rules}
    result = {}
    for key in RULE_DEFAULTS:
        value = values[key]
        try:
            if key == '233_all':
                text = str(value).lower()
                if text not in ('1', '0', 'true', 'false'):
                    raise ValueError()
                result[key] = text in ('1', 'true')
            elif key == 'min_rm_hr':
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    raise ValueError()
                result[key] = number
            else:
                number = int(str(value))
                if number < (0 if key == 'max_seeder_num' else 1):
                    raise ValueError()
                result[key] = number
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f'地图炮规则 {key} 的值无效') from None
    return result
