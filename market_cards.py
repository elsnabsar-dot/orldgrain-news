"""Daily buyer-price cards; manual dispatch previews unless explicitly enabled."""
import base64
import hashlib
import html
import json
import os
import re
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from PIL import Image, ImageDraw, ImageFont
from lxml import html as lxml_html

OUT = Path('market-preview')
ZONE = ZoneInfo('Europe/Saratov')
CROPS = {'wheat': ('Пшеница', '12.5'), 'sunflower': ('Подсолнечник', ''), 'barley': ('Ячмень', '')}
SLOTS = {'17 6 * * *': 'wheat', '17 10 * * *': 'sunflower', '17 14 * * *': 'barley'}


def request_json(url, method='GET', headers=None, payload=None):
    headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers['Content-Type'] = 'application/json'
    with urlopen(Request(url, data=data, headers=headers, method=method), timeout=35) as response:
        raw = response.read(10_000_001)
    if len(raw) > 10_000_000:
        raise ValueError('Ответ источника слишком большой.')
    return json.loads(raw)


def clean(value):
    return ' '.join(str(value or '').split())


def parse_rows(data, crop, today):
    groups = data if isinstance(data, list) else data.get('results')
    if not isinstance(groups, list):
        raise ValueError('Изменилась структура ответа площадки.')
    name, quality = CROPS[crop]
    rows = {}
    count = 0
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get('data'), list):
            raise ValueError('Нет списка предложений в ответе.')
        for item in group['data']:
            count += 1
            culture = item.get('culture') or {}
            if culture.get('name') != name or clean(culture.get('subName')).replace(',', '.') != quality:
                continue
            if item.get('market') is not False or item.get('auto') is not True:
                continue
            try:
                price = Decimal(str(item['price']))
                stamp = datetime.fromisoformat(item['dateTime']).date()
                if not price.is_finite() or not 0 < price <= 1_000_000:
                    continue
            except (KeyError, ValueError, TypeError, InvalidOperation):
                continue
            if not 0 <= (today - stamp).days <= 3:
                continue
            warehouse = item.get('warehouseObj') or {}
            company = clean(item.get('company'))
            terminal = clean(warehouse.get('title') or item.get('warehouse'))
            region = clean(warehouse.get('region') or group.get('city'))
            specs = clean(item.get('specs'))
            if not company or not terminal or not region:
                continue
            identity = [name, quality, item.get('companyInn') or company,
                        warehouse.get('id') or terminal, specs, item.get('railway'), 'CPT', 'VAT unknown']
            key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
            row = dict(key=key, company=company, terminal=terminal, region=region,
                       specs=specs, price=float(price), date=stamp.isoformat())
            old = rows.get(key)
            if old and old['date'] == row['date'] and old['price'] != row['price']:
                raise ValueError('В источнике конфликтующие цены одной позиции за одну дату.')
            if old is None or row['date'] > old['date']:
                rows[key] = row
    result = sorted(rows.values(), key=lambda x: (-datetime.fromisoformat(x['date']).toordinal(), x['company'], x['terminal']))
    print(f'{name}: получено {count}, прошло фильтр {len(result)}.')
    return result



BACKUP_SLUGS = {'wheat': 'pshenica', 'sunflower': 'podsolnechnik', 'barley': 'yachmen'}
BACKUP_ROOT = 'https://zernoagent.ru'


def match_wheat(position, specs):
    protein = r'\b(?:белок|протеин)\s*(?:(?:от|мин\.?|не менее|[≥>=])\s*)?(\d{1,2}(?:[.,]\d+)?)'
    explicit = re.findall(protein, f'{position} {specs}', re.I)
    if explicit and any(Decimal(x.replace(',', '.')) != Decimal('12.5') for x in explicit):
        return False
    return bool(explicit or re.search(r'\bпшеница\s+(?:мягкая\s+)?12[.,]5\b', position, re.I))


def parse_backup(raw, crop, today):
    document = lxml_html.fromstring(raw, parser=lxml_html.HTMLParser(encoding='utf-8', no_network=True))
    expected = ['f', 'r', 'k', 'q', 'v', 'd']
    rows = {}
    conflicts = set()
    seen = 0
    name, quality = CROPS[crop]
    for node in document.xpath('//table//tr[td]'):
        cells = node.xpath('./td')
        if len(cells) != len(expected) or any(t not in c.get('class', '').split() for t, c in zip(expected, cells)):
            continue
        seen += 1
        buyer, region, position, specs, price_text = (clean(x.text_content()) for x in cells[:5])
        company_links = cells[0].xpath('./a[starts-with(@href, "/pokupateli/")]')
        point_nodes = cells[0].xpath('./span[contains(concat(" ", normalize-space(@class), " "), " d ")]')
        if len(company_links) != 1 or len(point_nodes) > 1:
            continue
        company = clean(company_links[0].text_content())
        # Some buyer rows put the intake point in the company field only.
        # Keep those only if the company explicitly identifies a named facility.
        terminal = clean(point_nodes[0].text_content()) if point_nodes else (
            company if re.search(r'\b(?:элеватор|терминал|КХП|ККЗ|МЭЗ)\b', company, re.I) else '')
        if not company or not terminal or region in ('', '—', '-') or not specs or specs in ('—', '-'):
            continue
        if not re.match(r'\b' + name.casefold() + r'\b', position.casefold()) or (quality and not match_wheat(position, specs)):
            continue
        # The price cell carries the per-tonne value; warnings within it make that row ineligible.
        if not re.fullmatch(r'\d{1,3}(?: \d{3})*(?:[.,]\d{1,2})?\s*₽|\d{4,7}(?:[.,]\d{1,2})?\s*₽', price_text):
            continue
        price = Decimal(price_text.replace('₽', '').replace(' ', '').replace(',', '.'))
        if not 0 < price <= 1_000_000:
            continue
        segments = [clean(x) for x in cells[5].xpath('./text()') if clean(x)]
        date_values = [x for x in segments if re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', x)]
        if len(date_values) != 1 or not segments or segments[0].casefold() not in ('без ндс', 'с ндс'):
            continue
        try:
            stamp = datetime.strptime(date_values[0], '%d.%m.%Y').date()
        except ValueError:
            continue
        if not 0 <= (today - stamp).days <= 3:
            continue
        conditions = f'{terminal} {position} {specs}'
        cpt = bool(re.search(r'\bCPT\b', conditions, re.I))
        auto = bool(re.search(r'\bавто(?:доставк[а-я]*|мобильн[а-я]*(?:\s+транспорт[а-я]*)?)?\b', conditions, re.I))
        if re.search(r'\b(?:DAP|EXW|FCA|FOB|CIF|CFR)\b', conditions, re.I):
            continue  # Do not silently substitute a known different Incoterms basis.
        basis = 'CPT · авто' if cpt and auto else ('CPT · транспорт уточняйте' if cpt else
                 'На пункте приёмки · базис и транспорт уточняйте')
        vat = 'без НДС' if segments[0].casefold() == 'без ндс' else 'с НДС'
        identity = ['zernoagent', crop, company, terminal, region, position, specs, vat, basis]
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
        row = dict(key=key, company=company, terminal=terminal, region=region, position=position,
                   specs=specs, price=float(price), date=stamp.isoformat(), vat=vat, basis=basis)
        old = rows.get(key)
        if old is not None and old['date'] == row['date'] and old['price'] != row['price']:
            conflicts.add(key)
        if old is None or row['date'] > old['date']:
            rows[key] = row
    if seen == 0:
        raise ValueError('Зерноагент: таблица закупочных цен не распознана.')
    usable = [row for key, row in rows.items() if key not in conflicts]
    # One basis and one VAT regime per card; choose the best-supported regime only.
    for basis in ('CPT · авто', 'CPT · транспорт уточняйте', 'На пункте приёмки · базис и транспорт уточняйте'):
        for vat in ('без НДС', 'с НДС'):
            matching = [r for r in usable if r['basis'] == basis and r['vat'] == vat]
            if matching:
                print(f'{name}: Зерноагент — {len(matching)} сопоставимых цен ({basis}, {vat}).')
                return sorted(matching, key=lambda x: (-datetime.fromisoformat(x['date']).toordinal(), x['company'], x['terminal']))
    print(f'{name}: Зерноагент — нет подтверждённых свежих цен.')
    return []


def read_prices(crop, today):
    name, quality = CROPS[crop]
    source = 'https://api.silkagro.ru/api/prices/calc/?'+urlencode({'culture':name, 'sub_name':quality, 'basis':'CPT'})
    print('Источник для сверки:', source)
    primary_error = None
    try:
        rows = parse_rows(request_json(source), crop, today)
        if rows:
            return rows
    except (OSError, ValueError, TypeError, AttributeError) as error:
        primary_error = error
        detail = f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__
        print(f'{name}: Цена Зерна недоступна ({detail}).')
    source = f'{BACKUP_ROOT}/ceny/{BACKUP_SLUGS[crop]}/'
    print('Резерв для сверки:', source)
    try:
        request = Request(source, headers={'User-Agent':'WorldgrainPriceDigest/1.0'})
        with urlopen(request, timeout=25) as response:
            if urlsplit(response.geturl()).hostname != 'zernoagent.ru' or response.headers.get_content_type() != 'text/html':
                raise ValueError('Неожиданный адрес или формат резерва.')
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError('Ответ резерва слишком большой.')
        return parse_backup(raw, crop, today)
    except (OSError, ValueError, TypeError, lxml_html.etree.ParserError) as error:
        detail = f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__
        print(f'{name}: резерв недоступен ({detail}).')
        if primary_error is not None:
            raise RuntimeError(f'{name}: оба источника недоступны; публикации нет.') from None
        return []


def select_rows(rows):
    selected, companies = [], set()
    for row in rows:
        if row['company'] not in companies:
            selected.append(row)
            companies.add(row['company'])
        if len(selected) == 3:
            break
    for row in rows:
        if len(selected) == 3:
            break
        if row not in selected:
            selected.append(row)
    return selected


def fmt(value):
    return f'{value:,.2f}'.rstrip('0').rstrip('.').replace(',', ' ').replace('.', ',')


def font(size, bold=False):
    suffix = '-Bold' if bold else ''
    return ImageFont.truetype(f'/usr/share/fonts/truetype/dejavu/DejaVuSans{suffix}.ttf', size)


def label(draw, xy, text, width, size, color, bold=False):
    f = font(size, bold)
    if draw.textlength(text, font=f) > width:
        while text and draw.textlength(text + '…', font=f) > width:
            text = text[:-1]
        text = text.rstrip() + '…'
    draw.text(xy, text, font=f, fill=color)


def build(crop, rows, previous, now):
    OUT.mkdir(exist_ok=True)
    name, quality = CROPS[crop]
    title = name + (' 12,5' if quality else '')
    terms = rows[0].get('basis', 'CPT · авто') + ' · ' + rows[0].get('vat', 'НДС уточняется')
    image = Image.new('RGB', (1080, 1350), '#0D2722')
    draw = ImageDraw.Draw(image)
    white, gold, muted = '#F4F2E8', '#E6C477', '#ABC0B5'
    draw.rounded_rectangle((48, 48, 110, 110), radius=15, fill=gold)
    draw.text((66, 53), '1', font=font(42, True), fill='#0D2722')
    draw.text((135, 60), 'ПЕРВЫЙ ЗЕРНОВОЙ', font=font(36, True), fill=white)
    label(draw, (48, 147), title.upper(), 984, 53, white, True)
    draw.text((50, 220), 'ПРЕДЛОЖЕНИЯ ПОКУПАТЕЛЕЙ', font=font(25), fill=gold)
    draw.text((50, 269), f'Проверка {now:%d.%m.%Y, %H:%M} · Саратов', font=font(23), fill=muted)
    label(draw, (50, 310), terms, 980, 24, muted)
    parts = [f'🌾 <b>{html.escape(title)} — предложения покупателей</b>', '',
             f'Проверено {now:%d.%m.%Y, %H:%M} по Саратову.', '']
    for index, row in enumerate(rows):
        top = 365 + 267 * index
        draw.rounded_rectangle((48, top, 1032, top + 248), radius=20, fill='#183A31')
        company = re.sub(r'^(ООО|ПАО|АО)\s*', '', row['company']).strip('"«» ')
        label(draw, (72, top+17), company, 930, 29, white, True)
        label(draw, (72, top+61), row['terminal'], 930, 23, muted)
        details = ' · '.join(x for x in (row['region'], row.get('position', '')) if x)
        label(draw, (72, top+94), details, 930, 22, muted)
        draw.text((70, top+129), fmt(row['price'])+' ₽/т', font=font(48, True), fill=gold)
        old = previous.get(row['key'])
        change = 'Первая отметка'
        if old is not None:
            delta = row['price'] - old
            change = 'Без изменений' if delta == 0 else ('+' if delta > 0 else '−') + fmt(abs(delta)) + ' ₽/т'
        label(draw, (590, top+145), change, 412, 25, white, True)
        stamp = datetime.fromisoformat(row['date'])
        draw.text((72, top+207), f'Дата записи {stamp:%d.%m.%Y}', font=font(21), fill=muted)
        parts += [f'{index+1}. <b>{html.escape(company[:70])}</b> · {fmt(row["price"])} ₽/т',
                  html.escape((row['terminal']+' · '+row['region'])[:100]),
                  f'{change}. Запись {stamp:%d.%m.%Y}.', '']
    draw.line((48, 1191, 1032, 1191), fill='#416050', width=2)
    draw.text((50, 1210), 'Требования к качеству и оплату уточняйте.', font=font(24), fill=muted)
    draw.text((50, 1250), 'Подборка предложений · изменение с прошлой проверки', font=font(21), fill=muted)
    draw.text((50, 1292), '@worldgrain', font=font(30, True), fill=gold)
    parts += [html.escape(terms)+'. Качество и оплату уточняйте. Цены из прайсов покупателей.', '',
              '🌾 <a href="https://t.me/worldgrain">Первый Зерновой</a> — следите за ценами']
    caption = '\n'.join(parts)
    length = len(html.unescape(re.sub('<[^>]+>', '', caption)).encode('utf-16-le')) // 2
    if length > 1024:
        raise ValueError('Подпись превысила лимит Telegram.')
    path = OUT / f'{crop}.png'
    image.save(path, optimize=True)
    (OUT/f'{crop}.html').write_text(caption, encoding='utf-8')
    (OUT/f'{crop}-details.json').write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding='utf-8')
    return path, caption


def send(path, caption, token):
    boundary = 'Worldgrain' + uuid.uuid4().hex
    chunks = []
    fields = {'chat_id':'@worldgrain', 'caption':caption, 'parse_mode':'HTML', 'disable_notification':'true'}
    for key, value in fields.items():
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    chunks += [f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="card.png"\r\nContent-Type: image/png\r\n\r\n'.encode(),
               path.read_bytes(), f'\r\n--{boundary}--\r\n'.encode()]
    try:
        request = Request(f'https://api.telegram.org/bot{token}/sendPhoto', data=b''.join(chunks),
                          headers={'Content-Type':f'multipart/form-data; boundary={boundary}'})
        with urlopen(request, timeout=45) as response:
            result = json.load(response)
        if result.get('ok'):
            return result['result']['message_id']
    except Exception:
        pass
    raise RuntimeError('Отправка не подтверждена. Проверь канал. pending блокирует повтор до ручной сверки.')


def main():
    now = datetime.now(ZONE)
    event = os.environ.get('GITHUB_EVENT_NAME')
    recovery = (event == 'push' and os.environ.get('AUTHORIZED_RECOVERY') == '2026-12-09'
                and now.date().isoformat() == '2026-12-09')
    if event not in ('schedule', 'workflow_dispatch') and not recovery:
        raise ValueError('Запускай через GitHub Actions.')
    manual_live = recovery or (event == 'workflow_dispatch' and os.environ.get('PUBLISH') == 'true')
    preview = event == 'workflow_dispatch' and not manual_live
    if manual_live and os.environ.get('GITHUB_REF') != 'refs/heads/main':
        raise ValueError('Ручная публикация разрешена только из основной ветки.')
    if not preview and os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        print('Повтор запуска пропущен.')
        return
    crop = 'wheat' if recovery else (os.environ.get('PUBLISH_CROP') if manual_live else SLOTS.get(os.environ.get('SCHEDULE', '')))
    if not preview and crop not in CROPS:
        raise ValueError('Неизвестное расписание.')
    url = f'{os.environ["GITHUB_API_URL"]}/repos/{os.environ["GITHUB_REPOSITORY"]}/contents/.worldgrain-market-cards.json'
    headers = {'Authorization':'Bearer '+os.environ['GH_TOKEN'], 'Accept':'application/vnd.github+json'}
    branch = os.environ['GITHUB_REF_NAME']
    state = {'previous':{}, 'sent':{}, 'pending':None}
    sha = None
    try:
        stored = request_json(url+'?'+urlencode({'ref':branch}), headers=headers)
        sha = stored['sha']
        state = json.loads(base64.b64decode(stored['content']))
    except HTTPError as error:
        if error.code != 404:
            raise RuntimeError(f'GitHub HTTP {error.code}.') from None
    if not isinstance(state, dict) or not isinstance(state.get('previous'), dict) or not isinstance(state.get('sent'), dict):
        raise ValueError('Повреждён файл истории.')
    if not preview and state.get('pending'):
        raise RuntimeError('Есть незавершённая отправка pending. Требуется сверка с каналом.')
    for selected_crop in (list(CROPS) if preview else [crop]):
        slot = f'{now.date()}:{selected_crop}'
        if not preview and slot in state['sent']:
            print('Этот выпуск уже опубликован.')
            return
        name, quality = CROPS[selected_crop]
        rows = read_prices(selected_crop, now.date())
        selected = select_rows(rows)
        if not selected:
            print(f'{name}: свежих подходящих записей нет. Выпуск пропущен.')
            continue
        path, caption = build(selected_crop, selected, state['previous'], now)
        print(caption)
        if preview:
            continue
        token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
        if not token:
            raise ValueError('Нет TELEGRAM_BOT_TOKEN.')

        def save(current_sha):
            body = {'branch':branch, 'message':'Update market card history',
                    'content':base64.b64encode(json.dumps(state, ensure_ascii=False, indent=2).encode()).decode()}
            if current_sha:
                body['sha'] = current_sha
            return request_json(url, 'PUT', headers, body)['content']['sha']

        state['pending'] = {'slot':slot, 'run_id':os.environ.get('GITHUB_RUN_ID'), 'selected':selected}
        sha = save(sha)
        message_id = send(path, caption, token)
        print(f'Опубликован пост №{message_id}', flush=True)
        state['pending'] = None
        state['sent'][slot] = message_id
        state['sent'] = dict(sorted(state['sent'].items())[-180:])
        by_crop = state.setdefault('keys_by_crop', {})
        for old_key in by_crop.get(selected_crop, []):
            state['previous'].pop(old_key, None)
        by_crop[selected_crop] = [row['key'] for row in rows]
        state['previous'].update({row['key']:row['price'] for row in rows})
        try:
            save(sha)
        except Exception:
            raise RuntimeError(f'Пост №{message_id} отправлен, история не подтверждена. Проверь pending.') from None
    if preview:
        print('Предпросмотр готов в Artifacts → market-preview. Отправки не было.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print(str(error) if isinstance(error, (ValueError, RuntimeError)) else f'Ошибка {type(error).__name__}. Проверь источник и GitHub.')
        raise SystemExit(1)
