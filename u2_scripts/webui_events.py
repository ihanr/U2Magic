"""Read-only Chinese presentation of worker logs and the shared UC ledger."""
import re
import time
from urllib.parse import urlsplit, urlunsplit

LINE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\s*\|\s*([A-Z]+)\b.*? - (.*)$')
SENT = re.compile(r'Sent a ([\d.]+)x upload and ([\d.]+)x download magic to torrent ([0-9a-f]{40}), tid: (\d+),(?: source (\w+),)? user (\w+), duration (\d+)h, uc usage (\d+), 24h total (\d+)')


def redact(text):
    def url(match):
        try:
            parts = urlsplit(match.group())
            host = parts.hostname or '[地址隐藏]'
            if ':' in host:
                host = '[' + host + ']'
            if parts.port:
                host += ':' + str(parts.port)
            return urlunsplit((parts.scheme, host, parts.path, '[参数已隐藏]' if parts.query else '', ''))
        except ValueError:
            return '[地址已隐藏]'
    text = re.sub(r'(?im)(\b(?:authorization|cookie|set-cookie)\s*[:=]\s*)[^\r\n]*', r'\1[已隐藏]', str(text))
    text = re.sub(r'https?://[^\s\'"<>]+', url, text)
    text = re.sub(r'(?i)\|\s*data\s*:.*', '| 提交字段已隐藏', text)
    text = re.sub(r'''(?ix)(["']?(?:password|token|cookie|nexusphp_u2|authorization|passkey|secure|_csrf)["']?\s*[:=]\s*)(?:["'][^"']*["']|[^,\s}]+)''', r'\1[已隐藏]', text)
    return text


def translate(stamp, level, message):
    event = dict(time=stamp[:19], stamp=stamp, level=level, kind='other', title='脚本事件',
                 detail='此消息尚未分类，可查看脱敏原文。', node='', tid='', count=1, raw=redact(message))
    sent = SENT.search(message)
    if sent:
        ur, dr, h, tid, source, user, hours, cost, total = sent.groups()
        scope = {'self':'自己','all':'全员'}.get(user, '指定用户')
        origin = {'map':'地图炮','regular':'常规放魔'}.get(source, '历史放魔')
        event.update(kind='sent', title=f'{origin}已发送：{scope} {ur}x 上传 / {dr}x 下载',
                     detail=f'TID {tid} · 持续 {hours} 小时 · 消耗 {int(cost):,} UC',
                     tid=tid, source=origin, user=scope, cost=int(cost), total=int(total), hash=h)
    elif match := re.search(r'id: (\d+): ([\d.]+)x upload magic existed!',message):
        event.update(kind='existing', title=f'已有 {match[2]}x 上传魔法，未重复施放',
                     detail='这是检测结果，不是一次新的成功施魔。',tid=match[1])
    elif match := re.search(r'^\[(.+?)\] (\d+) candidate torrent\(s\) passed qB filters',message):
        event.update(kind='candidate',node=match[1],title=f'{match[1]} 有 {match[2]} 个候选通过 qB 初筛',
                     detail='初筛通过后仍需核实种子、已有优惠与预算；不等于已放魔。')
    elif match := re.search(r'^\[(.+?)\] Map magic selected (\d+)/(\d+) torrent\(s\)',message):
        event.update(kind='scan',node=match[1],selected=int(match[2]),quota=int(match[3]),
                     title=f'{match[1]} 地图炮选中 {match[2]} / {match[3]} 个候选',detail='选中候选不代表发送成功，最终以已发送记录为准。')
    elif 'Failed to connect to qbittorrent' in message or 'Map magic qB query failed' in message:
        event.update(kind='qb_error',title='qB 连接失败，本次节点查询未完成',detail='请检查该节点连接；此日志本身不能证明整个脚本已停止。')
    elif 'No torrent data returned' in message:
        event.update(kind='empty',title='qB 未返回种子数据，本次跳过',detail='可能是空列表或请求失败，需结合相邻连接错误判断。')
    elif 'history did not match qB metadata' in message:
        event.update(kind='mismatch',title='U2 与 qB 种子信息不匹配，延后重查',detail='暂不对无法核实的种子施魔，避免操作错误 TID。')
    elif 'using web fallback' in message or 'using web fallback' in message.lower():
        event.update(kind='fallback',title='U2 API 暂无可用结果，改用网页核实',detail='查询方式发生改变，不表示已经施放魔法。')
    elif 'magic already recorded, skipped' in message:
        match=re.search(r'id: (\d+)',message)
        event.update(kind='recorded',title='账本已记录有效魔法，本次跳过',detail='未重复提交，也不会产生一条新的成功记录。',tid=match[1] if match else '')
    elif '24h UC cap reached' in message or 'ucoin usage exceeded' in message:
        event.update(kind='budget',title='已达到 24 小时 UC 上限，本次不施放',detail='常规放魔和所有地图炮节点共用该预算。')
    elif 'exceeds single-magic cap' in message or 'too expensive' in message:
        event.update(kind='budget',title='单次费用超过 UC 上限，本次不施放',detail='不会为了完成本轮而突破费用限制。')
    elif 'POST outcome uncertain' in message:
        event.update(kind='uncertain',title='施魔响应不确定，保留 UC 预留',detail='不能认定成功或失败；保守保留预算并防止立即重复提交。')
    elif 'Failed to send magic' in message:
        event.update(kind='failed',title='魔法提交失败，请检查详情',detail='没有确认施放成功，不计入成功次数。')
    elif 'Downloaded page:' in message:
        event.update(kind='page',title='已获取 U2 页面',detail='页面读取完成，不代表已发送魔法。')
    elif match := re.search(r'Found (\d+) torrent',message):
        event.update(kind='scan',title=f'地图炮发现 {match[1]} 个候选',detail='正在核实候选条件，尚未确认施放结果。')
    elif level in ('ERROR','CRITICAL'):
        event.update(kind='error',title='脚本报告异常，需结合后续日志判断',detail='异常详情见脱敏原文；进程运行状态以页面顶部为准。')
    elif level=='WARNING':
        event.update(kind='warning',title='脚本提示注意事项',detail='未将此提示推断为成功、失败或进程停止。')
    for field in ('title', 'detail', 'node'):
        event[field] = redact(event[field])
    return event


def summarize_logs(lines):
    events=[]
    seen=set()
    for line in lines:
        match=LINE.match(line)
        if not match or match.groups() in seen:
            continue
        seen.add(match.groups())
        events.append(translate(*match.groups()))
    events.sort(key=lambda event:event['stamp'],reverse=True)
    sent=[event for event in events if event['kind']=='sent']
    skipped={'existing','recorded','mismatch','budget'}
    errors={'qb_error','failed','uncertain','error'}
    summary=dict(sent_magics=len(sent),sent_torrents=len({event['tid'] for event in sent}),
                 spent_uc=sum(event['cost'] for event in sent),
                 skipped=sum(event['kind'] in skipped for event in events),
                 errors=sum(event['kind'] in errors for event in events),events=len(events),
                 from_time=events[-1]['time'] if events else '',to_time=events[0]['time'] if events else '')
    grouped={}
    scans={}
    for event in events:
        if event['kind']=='scan' and event.get('node') and event['node'] not in scans:
            scans[event['node']]=event
        key=(event['kind'],event['node'],event['tid'],event['title']) if event['kind'] in ('candidate','existing','empty','qb_error','mismatch','recorded','page') else event['stamp']+event['raw']
        if key in grouped:
            grouped[key]['count']+=1
            grouped[key]['first_time']=event['time']
        else:
            grouped[key]=dict(event,first_time=event['time'])
    return dict(events=list(grouped.values())[:200],summary=summary,scans=scans,
                window_note='每个日志文件最多读取末尾 512 KiB；统计仅覆盖该日志窗口，非完整本轮或全天。')


def summarize_budget(ledger,config,now=None):
    now=time.time() if now is None else now
    def amount(value):
        try:
            return max(0,int(value))
        except (ValueError,TypeError,OverflowError):
            return 0
    used=reserved=0
    conservative=False
    for key,record in (ledger or {}).items():
        if not isinstance(record,dict):
            continue
        if key.startswith('budget:'):
            value=amount(record.get('amount'))
            within_window = amount(record.get('ts')) + 86400 > now
            if record.get('pending') or within_window:
                used+=value
                if record.get('pending') or record.get('uncertain'):
                    reserved+=value
                    conservative=True
        elif not record.get('budget_managed'):
            value=amount(record.get('uc') or record.get('spent_uc'))
            used+=value
            conservative |= value>0
    return dict(available=ledger is not None,used=used,reserved=reserved,conservative=conservative,
                limit=amount(config.get('TOTAL_UC_MAX')),single_limit=amount(config.get('UC_MAX')))
