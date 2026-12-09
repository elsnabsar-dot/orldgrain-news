"""Collect compact daily observations and publish one weekly six-crop card."""
import base64
import hashlib
import html
import json
import os
import re
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from PIL import Image, ImageDraw
import market_cards as common

OUT = Path('weekly-preview')
CROPS = {
    'Пшеница': ['Пшеница'],
    'Подсолнечник': ['Подсолнечник'],
    'Чечевица': ['Чечевица', 'Чечевица красная', 'Чечевица зеленая', 'Чечевица зелёная'],
    'Нут': ['Нут'],
    'Кукуруза': ['Кукуруза'],
    'Лён': ['Лён'],
}
COLLECT_CRON = '47 14 * * *'
WEEKLY_CRON = '17 15 * * 5'


def normalize(payload, expected, today):
    groups = payload if isinstance(payload, list) else payload.get('results')
    if not isinstance(groups, list):
        raise ValueError('Изменилась структура данных площадки.')
    observations = {}
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get('data'), list):
            raise ValueError('Нет массива data в ответе.')
        for row in group['data']:
            culture = row.get('culture') or {}
            if culture.get('name') not in expected:
                continue
            if row.get('market') is not False or row.get('auto') is not True:
                continue
            try:
                stamp = datetime.fromisoformat(row['dateTime']).date()
                price = Decimal(str(row['price']))
                if not price.is_finite() or not 0 < price <= 1_000_000:
                    continue
            except (KeyError, ValueError, TypeError, InvalidOperation):
                continue
            if not 0 <= (today-stamp).days <= 3:
                continue
            warehouse = row.get('warehouseObj') or {}
            company = common.clean(row.get('companyInn') or row.get('company'))
            terminal = common.clean(warehouse.get('id') or row.get('warehouse'))
            if not company or not terminal:
                continue
            # A grade, quality requirements or transport change creates a new series.
            identity = [culture.get('name'), common.clean(culture.get('subName')),
                        company, terminal, common.clean(row.get('specs')),
                        row.get('railway'), 'CPT', 'VAT unknown']
            key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
            value = [float(price), stamp.isoformat()]
            old = observations.get(key)
            if old and old[1] == value[1] and old[0] != value[0]:
                raise ValueError('Конфликт цен одной позиции за одну дату.')
            if old is None or value[1] > old[1]:
                observations[key] = value
    return observations



AGENT_ORIGIN = 'https://zernoagent.ru'
AGENT_CROPS = {
    'Пшеница': 'pshenica',
    'Подсолнечник': 'podsolnechnik',
    'Чечевица': 'chechevica',
    'Кукуруза': 'kukuruza',
    'Лён': 'len',
}
SILK_SERIES = 'silk-cpt-auto'
AGENT_SERIES = 'buyer-intake-net'


class BuyerPriceTable(HTMLParser):
    """Read only the public price-table cells; ignore phone links and verification timestamps."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.skip = []
        self.company = None
        self.terminal = []
        self.in_terminal = False

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = set(attrs.get('class', '').split())
        if self.skip:
            if tag not in ('br', 'img', 'input', 'meta', 'link', 'hr'):
                self.skip.append(tag)
            return
        if tag in ('script', 'style') or classes & {'tel', 'prov'}:
            self.skip.append(tag)
            return
        if tag == 'tr':
            self.row = []
            self.cell = None
            self.company = None
            self.terminal = []
            self.in_terminal = False
        elif tag == 'td' and self.row is not None:
            self.cell = [attrs.get('class', ''), []]
        elif tag == 'a' and self.cell and self.cell[0] == 'f':
            href = attrs.get('href', '')
            if re.fullmatch(r'/pokupateli/[\w-]+/?', href):
                self.company = href.rstrip('/')
        elif tag == 'span' and self.cell and self.cell[0] == 'f' and 'd' in classes:
            self.in_terminal = True

    def handle_endtag(self, tag):
        if self.skip:
            if self.skip[-1] == tag:
                self.skip.pop()
            return
        if tag == 'td' and self.cell is not None:
            self.row.append((self.cell[0], common.clean(' '.join(self.cell[1]))))
            self.cell = None
        elif tag == 'span':
            self.in_terminal = False
        elif tag == 'tr' and self.row is not None:
            if [key for key, _ in self.row] == ['f', 'r', 'k', 'q', 'v', 'd']:
                self.rows.append((self.company, common.clean(' '.join(self.terminal)),
                                  [value for _, value in self.row]))
            self.row = None

    def handle_data(self, data):
        if not self.skip and self.cell is not None:
            self.cell[1].append(data)
            if self.in_terminal:
                self.terminal.append(data)


def normalize_buyer_table(raw, expected, today):
    parser = BuyerPriceTable()
    parser.feed(raw)
    if not parser.rows:
        raise ValueError('Не найдена таблица цен покупателей.')
    observations = {}
    conflicts = set()
    for company, terminal, fields in parser.rows:
        _, region, grade, quality, quote, terms = fields
        if not company or any(x in ('', '-', '—') for x in (terminal, region, quality)):
            continue
        if expected.casefold().replace('ё', 'е') not in grade.casefold().replace('ё', 'е'):
            continue
        # The site clips specs at 140 characters in some rows. Do not claim
        # comparability if the published requirements may have been truncated.
        if len(quality) >= 140 or quality.endswith(('…', '...')):
            continue
        if not terms.casefold().startswith('без ндс'):
            continue
        stamp_match = re.search(r'\b\d{2}\.\d{2}\.\d{4}\b', terms)
        price_match = re.fullmatch(r'(\d[\d ]{0,14})\s*₽', quote)
        if not stamp_match or not price_match:
            continue
        try:
            stamp = datetime.strptime(stamp_match[0], '%d.%m.%Y').date()
            price = int(price_match[1].replace(' ', ''))
        except ValueError:
            continue
        if not (0 <= (today-stamp).days <= 3 and 1000 <= price <= 300000):
            continue
        conditions = f'{terminal} {quality}'.casefold()
        # Distinguish explicit bases and transport; don't promote unknowns to CPT/auto.
        bases = sorted(set(re.findall(r'\b(?:cpt|dap|fca|exw|fob|cif|cfr|dpu|ddp)\b',
                                      conditions)))
        road = bool(re.search(r'\bавто\w*', conditions))
        rail = bool(re.search(r'железнодорож\w*|\bж[/.]?д\b|\bвагон\w*', conditions))
        key = hashlib.sha256(json.dumps([AGENT_SERIES, company, terminal, region, grade, quality,
                                          bases, road, rail, 'без НДС'],
                                         ensure_ascii=False).encode()).hexdigest()
        value = [price, stamp.isoformat()]
        old = observations.get(key)
        if old is not None and old[1] == value[1] and old[0] != value[0]:
            conflicts.add(key)
            continue
        if old is None or value[1] > old[1]:
            observations[key] = value
    return {key: value for key, value in observations.items() if key not in conflicts}


def buyer_snapshot(label, today):
    if label not in AGENT_CROPS:
        raise ValueError('У резервного источника нет проверенной страницы этой культуры.')
    url = f'{AGENT_ORIGIN}/ceny/{AGENT_CROPS[label]}/'
    request = Request(url, headers={'User-Agent': 'WorldgrainWeeklyMarket/1.0'})
    with urlopen(request, timeout=12) as response:
        destination = urlsplit(response.geturl())
        if destination.scheme != 'https' or destination.hostname != 'zernoagent.ru':
            raise ValueError('Источник перенаправил запрос за пределы ожидаемого сайта.')
        body = response.read(2_000_001)
    if len(body) > 2_000_000:
        raise ValueError('Ответ резервной площадки слишком большой.')
    return normalize_buyer_table(body.decode('utf-8'), label, today)


def request_failure(error):
    return f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__


def collect_one(label, aliases, today):
    merged = {}
    failed = False
    for alias in aliases:
        url = 'https://api.silkagro.ru/api/prices/calc/?' + urlencode(
            {'culture': alias, 'sub_name': '', 'basis': 'CPT'})
        try:
            values = normalize(common.request_json(url), aliases, today)
            for key, value in values.items():
                old = merged.get(key)
                if old and old[1] == value[1] and old[0] != value[0]:
                    raise ValueError('Конфликт цен вариантов названия культуры.')
                if old is None or value[1] > old[1]:
                    merged[key] = value
        except (OSError, ValueError, TypeError) as error:
            failed = True
            print(f'{label}: основной источник недоступен ({request_failure(error)}).')
            # Other aliases use the same endpoint, so stop on an explicit
            # host-level refusal or removed route.
            if isinstance(error, HTTPError) and error.code in (401, 403, 404, 429, 451):
                break
    if merged and not failed:
        return {'status': 'ok', 'rows': merged, 'series': SILK_SERIES}
    try:
        fallback = buyer_snapshot(label, today)
        if fallback:
            return {'status': 'ok', 'rows': fallback, 'series': AGENT_SERIES}
        if not failed:
            return {'status': 'ok', 'rows': {}, 'series': SILK_SERIES}
        return {'status': 'ok', 'rows': {}, 'series': AGENT_SERIES}
    except (OSError, ValueError, TypeError) as error:
        print(f'{label}: резервный источник без данных ({request_failure(error)}).')
        return {'status': 'error' if failed else 'ok', 'rows': {}, 'series': SILK_SERIES}


def collect(today):
    def fetch(entry):
        label, aliases = entry
        value = collect_one(label, aliases, today)
        print(f'{label}: наблюдений {len(value["rows"])} · {value["series"]} · {value["status"]}.')
        return label, value
    with ThreadPoolExecutor(max_workers=3) as executor:
        return dict(executor.map(fetch, CROPS.items()))


def compare(old, current):
    result = {}
    for label in CROPS:
        before, after = old.get(label, {}), current.get(label, {})
        if before.get('status') != 'ok' or after.get('status') != 'ok':
            result[label] = {'status': 'Ошибка получения данных'}
            continue
        source = before.get('series', SILK_SERIES)
        if source != after.get('series', SILK_SERIES):
            result[label] = {'status': 'Нужна история на том же базисе'}
            continue
        left, right = before.get('rows', {}), after.get('rows', {})
        keys = set(left) & set(right)
        if not keys:
            result[label] = {'status': 'Нет сопоставимых позиций'}
            continue
        changes = [round(right[key][0] - left[key][0], 2) for key in keys]
        result[label] = {'status': 'ok', 'up': sum(x > 0 for x in changes),
                         'down': sum(x < 0 for x in changes), 'same': sum(x == 0 for x in changes),
                         'total': len(changes), 'series': source}
    return result


def render(stats, start, end, provisional=False):
    OUT.mkdir(exist_ok=True)
    image = Image.new('RGB', (1080, 1440), '#0D2722')
    draw = ImageDraw.Draw(image)
    gold, white, muted = '#E6C477', '#F4F2E8', '#ABC0B5'
    draw.text((48, 46), 'ПЕРВЫЙ ЗЕРНОВОЙ', font=common.font(38, True), fill=gold)
    draw.text((48, 120), 'КТО МЕНЯЕТ ЗАКУПКУ', font=common.font(43, True), fill=white)
    draw.text((50, 190), f'{start} — {end}', font=common.font(27), fill=muted)
    draw.text((50, 235), 'Наблюдаемые закупочные цены · сопоставимые позиции', font=common.font(24), fill=muted)
    parts = ['🌾 <b>Кто меняет закупку</b>', f'{start} — {end}', '']
    for index, (label, value) in enumerate(stats.items()):
        top = 300 + index * 160
        draw.rounded_rectangle((48, top, 1032, top+140), radius=18, fill='#183A31')
        draw.text((72, top+14), label.upper(), font=common.font(28, True), fill=white)
        if value['status'] == 'ok':
            up, down, same = value['up'], value['down'], value['same']
            draw.text((74, top+65), f'↑ {up}', font=common.font(32, True), fill=gold)
            draw.text((295, top+65), f'↓ {down}', font=common.font(32, True), fill='#F0A78E')
            draw.text((518, top+65), f'= {same}', font=common.font(32, True), fill=muted)
            draw.text((750, top+76), f'Всего {value["total"]}', font=common.font(22), fill=muted)
            scope = 'CPT, авто' if value['series'] == SILK_SERIES else 'Пункт приёмки, без НДС'
            draw.text((470, top+20), scope, font=common.font(21), fill=muted)
            parts.append(f'{label} ({scope}): ↑ {up} · ↓ {down} · без изменений {same}.')
        else:
            common.label(draw, (74, top+72), value['status'], 920, 25, muted)
            parts.append(f'{label}: {value["status"].lower()}.')
    draw.text((50, 1280), '↑ рост · ↓ снижение · = без изменений', font=common.font(24), fill=muted)
    draw.text((50, 1325), 'Сравниваем одинаковые позиции внутри одной площадки.', font=common.font(21), fill=muted)
    draw.text((50, 1380), '@worldgrain', font=common.font(29, True), fill=gold)
    if provisional:
        draw.text((690, 1388), 'НАКАПЛИВАЕМ ИСТОРИЮ', font=common.font(19), fill=muted)
    parts += ['', 'Одна позиция — покупатель, пункт приёмки и качество. По пшенице учитывается белок.',
              'Базисы и площадки не смешиваем. Для CPT НДС уточняется.', '',
              '🌾 <a href="https://t.me/worldgrain">Первый Зерновой</a> — следите за рынком']
    caption = '\n'.join(parts)
    if len(html.unescape(re.sub('<[^>]+>', '', caption)).encode('utf-16-le')) // 2 > 1024:
        raise ValueError('Подпись превысила лимит Telegram.')
    path = OUT/'weekly.png'
    image.save(path, optimize=True)
    (OUT/'caption.html').write_text(caption, encoding='utf-8')
    (OUT/'statistics.json').write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding='utf-8')
    return path, caption


def main():
    now = datetime.now(common.ZONE)
    today = now.date()
    event = os.environ.get('GITHUB_EVENT_NAME')
    cron = os.environ.get('SCHEDULE', '')
    recovery = (event == 'push' and os.environ.get('AUTHORIZED_RECOVERY') == '2026-12-09'
                and today.isoformat() == '2026-12-09' and os.environ.get('GITHUB_REF_NAME') == 'main')
    if event not in ('schedule', 'workflow_dispatch') and not recovery:
        raise ValueError('Запускай через GitHub Actions.')
    mode = os.environ.get('WEEKLY_MODE', 'preview') if event == 'workflow_dispatch' else ''
    if recovery:
        cron = COLLECT_CRON
    if event == 'workflow_dispatch' and mode not in ('preview', 'collect', 'publish'):
        raise ValueError('Неизвестный режим ручного запуска.')
    if event == 'workflow_dispatch' and mode != 'preview':
        if os.environ.get('GITHUB_REF_NAME') != 'main':
            raise ValueError('Запись и публикация разрешены только из main.')
        cron = COLLECT_CRON if mode == 'collect' else WEEKLY_CRON
    preview = event == 'workflow_dispatch' and mode == 'preview'
    if not preview and cron not in (COLLECT_CRON, WEEKLY_CRON):
        raise ValueError('Неизвестное расписание.')
    if not preview and os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        print('Повтор запуска пропущен.'); return
    url = f'{os.environ["GITHUB_API_URL"]}/repos/{os.environ["GITHUB_REPOSITORY"]}/contents/.worldgrain-weekly-history.json'
    headers = {'Authorization': 'Bearer '+os.environ['GH_TOKEN'], 'Accept': 'application/vnd.github+json'}
    branch = os.environ['GITHUB_REF_NAME']
    state = {'days': {}, 'sent': {}, 'pending': None}
    sha = None
    try:
        stored = common.request_json(url+'?'+urlencode({'ref': branch}), headers=headers)
        sha = stored['sha']
        state = json.loads(base64.b64decode(stored['content']))
    except HTTPError as error:
        if error.code != 404:
            raise RuntimeError(f'GitHub HTTP {error.code}.') from None
    if not isinstance(state.get('days'), dict) or not isinstance(state.get('sent'), dict):
        raise ValueError('Файл истории повреждён.')

    def save():
        body = json.dumps(state, ensure_ascii=False, separators=(',', ':')).encode()
        if len(body) > 900_000:
            raise ValueError('История превысила лимит. Нужна настройка хранения.')
        payload = {'branch': branch, 'message': 'Update weekly crop observations',
                   'content': base64.b64encode(body).decode()}
        if sha:
            payload['sha'] = sha
        return common.request_json(url, 'PUT', headers, payload)['content']['sha']

    # Always fetch today's data, even if the daily collection job was delayed.
    snapshot = collect(today)
    if not any(x['status'] == 'ok' and x['rows'] for x in snapshot.values()):
        raise RuntimeError('Свежих данных нет ни по одной культуре. История не записана.')
    day = today.isoformat()
    if not preview:
        existing = state['days'].get(day, {})
        for label, value in snapshot.items():
            if value['status'] == 'error' and existing.get(label, {}).get('status') == 'ok':
                snapshot[label] = existing[label]
        state['days'][day] = snapshot
        cutoff = (today-timedelta(days=14)).isoformat()
        state['days'] = {key: value for key, value in state['days'].items() if key >= cutoff}
        sha = save()
        print('Ежедневный архив сохранён.')
        if cron == COLLECT_CRON:
            return
    candidates = []
    for day_key in state['days']:
        age = (today-datetime.fromisoformat(day_key).date()).days
        if 6 <= age <= 8:
            candidates.append((abs(age-7), day_key))
    baseline = min(candidates)[1] if candidates else None
    if baseline:
        stats = compare(state['days'][baseline], snapshot)
        start = datetime.fromisoformat(baseline).strftime('%d.%m.%Y')
    else:
        stats = {label: {'status': 'Накапливаем историю'} for label in CROPS}
        start = 'Начало наблюдений'
    path, caption = render(stats, start, today.strftime('%d.%m.%Y'), not baseline)
    if preview:
        print('Предпросмотр готов. Канал и архив не изменены.')
        return
    if not baseline or not any(x['status'] == 'ok' for x in stats.values()):
        print('Недостаточно сопоставимой истории за 6–8 дней. Недельный выпуск пропущен.')
        return
    week = f'{today.isocalendar().year}-W{today.isocalendar().week:02}'
    if state.get('pending'):
        raise RuntimeError('Есть pending — проверь канал перед следующей отправкой.')
    if week in state['sent']:
        print('Недельный выпуск уже отправлен.'); return
    token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    if not token:
        raise ValueError('Нет TELEGRAM_BOT_TOKEN.')
    state['pending'] = {'week': week, 'run_id': os.environ.get('GITHUB_RUN_ID')}
    sha = save()
    message_id = common.send(path, caption, token)
    print(f'Опубликован недельный пост №{message_id}', flush=True)
    state['pending'] = None
    state['sent'][week] = message_id
    state['sent'] = dict(sorted(state['sent'].items())[-20:])
    try:
        save()
    except Exception:
        raise RuntimeError(f'Пост №{message_id} отправлен. Сохранение истории не подтверждено, проверь pending.') from None


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(str(error) if isinstance(error, (ValueError, RuntimeError)) else f'Ошибка {type(error).__name__}. Проверь источник и GitHub.')
        raise SystemExit(1)
