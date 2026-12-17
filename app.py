import os, json, sqlite3, secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE = Path(__file__).parent
DB_PATH = os.getenv('DATABASE_PATH', str(BASE / 'data' / 'hunter.db'))
ADMIN_TOKEN = os.getenv('ADMIN_TOKEN', '')
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
app = FastAPI(title='Ozon Hunter API', version='1.0.0', description='Каталог и рейтинг товаров Ozon Hunter')

BLOCKED_TERMS = ('оруж', 'пистолет', 'винтовк', 'ружь', 'патрон', 'боеприпас', 'нож', 'кинжал', 'меч', 'арбалет', 'электрошок', 'перцовый баллончик', 'самообор', 'алкогол', 'сигарет', 'вейп', 'никотин', 'наркот', 'марихуан', 'каннабис', 'казино', 'ставк', 'лотерея', 'порно', 'эротическ')
def is_allowed_product(name: str, category: str) -> bool:
    haystack = (name + ' ' + category).casefold()
    return not any(term in haystack for term in BLOCKED_TERMS)

class ProductIn(BaseModel):
    external_id: Optional[str] = None
    name: str = Field(min_length=2, max_length=500)
    category: str = Field(default='Другое', max_length=100)
    price: float = Field(gt=0)
    rating: Optional[float] = Field(default=None, ge=0, le=5)
    reviews: Optional[int] = Field(default=None, ge=0)
    seller: Optional[str] = None
    seller_verified: bool = False
    median_price: Optional[float] = Field(default=None, gt=0)
    url: Optional[str] = None
    image_url: Optional[str] = None
    source: str = 'manual'
    checked_at: Optional[str] = None
class ImportBody(BaseModel):
    products: list[ProductIn] = Field(min_length=1, max_length=1000)
class ProductOut(ProductIn):
    id: int
    hunter_score: int
    data_coverage: int
    updated_at: str

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn
def init_db():
    with db() as c:
        c.execute('''CREATE TABLE IF NOT EXISTS products (
          id INTEGER PRIMARY KEY AUTOINCREMENT, external_id TEXT UNIQUE, name TEXT NOT NULL,
          category TEXT NOT NULL, price REAL NOT NULL, rating REAL, reviews INTEGER,
          seller TEXT, seller_verified INTEGER NOT NULL DEFAULT 0, median_price REAL,
          url TEXT, image_url TEXT, source TEXT NOT NULL DEFAULT 'manual', checked_at TEXT,
          updated_at TEXT NOT NULL)''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_products_category ON products(category)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_products_score ON products(rating, reviews)')
init_db()
def calc_score(p):
    score = 0.0; known = 0
    if p['rating'] is not None:
        score += max(0, min(40, (float(p['rating']) - 3) * 20)); known += 1
    if p['reviews'] is not None:
        import math
        score += 25 * (math.log10(int(p['reviews']) + 1) / math.log10(10001)); known += 1
    if p['median_price'] is not None:
        score += 20 * max(0, min(1, (float(p['median_price']) - float(p['price'])) / float(p['median_price']) + .5)); known += 1
    if p['seller_verified']:
        score += 10; known += 1
    if p['checked_at']:
        try:
            d = datetime.fromisoformat(p['checked_at'].replace('Z', '+00:00'))
            if d.tzinfo is None: d = d.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - d).total_seconds() / 86400
            if age >= -1: score += 5 * max(0, 1 - age / 7)
            known += 1
        except Exception: pass
    return round(score), round(known / 5 * 100)
def row_out(r):
    p = dict(r); s, coverage = calc_score(p)
    p['seller_verified'] = bool(p['seller_verified'])
    p['hunter_score'] = s; p['data_coverage'] = coverage
    return p

def extract_sizes(item):
    import re
    found = set()
    size_keys = {'size', 'sizes', 'available_sizes', 'size_name', 'size_value', 'clothing_size', 'variant', 'variants', 'options', 'characteristics', 'attributes'}
    pattern = re.compile(r'(?<![A-ZА-Я0-9])(?:XXS|XS|S|M|L|XL|XXL|XXXL|2XL|3XL|4XL|5XL|\d{2,3})(?![A-ZА-Я0-9])', re.I)
    def walk(value, key=''):
        if isinstance(value, dict):
            for k, v in value.items():
                if str(k).casefold() in size_keys or key in size_keys: walk(v, str(k).casefold())
        elif isinstance(value, (list, tuple)):
            for v in value: walk(v, key)
        elif isinstance(value, (str, int, float)) and key in size_keys:
            found.update(pattern.findall(str(value).upper()))
    for key in size_keys:
        if key in item: walk(item[key], key)
    order = {'XXS':0,'XS':1,'S':2,'M':3,'L':4,'XL':5,'XXL':6,'XXXL':7,'2XL':8,'3XL':9,'4XL':10,'5XL':11}
    return sorted(found, key=lambda x: (0, order[x]) if x in order else (1, int(x) if x.isdigit() else 999))

def query_relevant(query, product):
    import re
    stop = {'для','с','со','и','в','на','по','до','от','из','под','без','новый','новая','новое','купить','ozon'}
    tokens = [x for x in re.findall(r'[a-zа-яё0-9]+', query.casefold()) if len(x) > 2 and x not in stop]
    if not tokens: return True
    haystack = (product.get('name', '') + ' ' + product.get('category', '')).casefold()
    return any(token in haystack for token in tokens)

def normalize_search_product(item):
    title = item.get('title') or item.get('name') or item.get('product_name')
    price = item.get('price') or item.get('current_price') or item.get('card_price')
    if isinstance(price, dict): price = price.get('value') or price.get('amount')
    try: price = float(str(price).replace(' ', '').replace(',', '.').replace('₽', ''))
    except (TypeError, ValueError): return None
    if not title or price <= 0: return None
    pid = item.get('id') or item.get('sku') or item.get('product_id')
    url = item.get('url') or item.get('link') or item.get('product_url')
    if not url and pid: url = f'https://www.ozon.ru/product/{pid}/'
    rating = item.get('rating')
    reviews = item.get('reviews') or item.get('review_count') or item.get('reviews_count')
    try: rating = float(rating) if rating is not None else None
    except (TypeError, ValueError): rating = None
    try: reviews = int(reviews) if reviews is not None else None
    except (TypeError, ValueError): reviews = None
    seller = item.get('seller')
    if isinstance(seller, dict): seller = seller.get('name')
    images = item.get('images') or item.get('photos') or []
    image = item.get('image') or (images[0] if images else None)
    if isinstance(image, dict): image = image.get('url')
    category = item.get('category') or item.get('category_name') or 'Найдено на Ozon'
    return {'external_id': str(pid or url or title), 'name': str(title)[:500],
            'category': str(category)[:100], 'price': price, 'rating': rating,
            'reviews': reviews, 'sizes': extract_sizes(item),
            'seller': str(seller or '')[:250], 'url': url, 'image_url': image,
            'source': 'ozon_live_search', 'checked_at': datetime.now(timezone.utc).isoformat()}

@app.get('/api/search')
def search_ozon(q: str = Query(..., min_length=2, max_length=180),
                max_price: Optional[float] = Query(None, gt=0),
                min_rating: float = Query(0, ge=0, le=5),
                sort: str = 'score', size: Optional[str] = None, limit: int = Query(30, ge=1, le=50)):
    api_key = os.getenv('API_SH_KEY', '').strip()
    if not api_key:
        raise HTTPException(status_code=503, detail={
            'code': 'provider_not_configured',
            'message': 'Источник поиска ещё не подключён. Нужен API.SH API key в переменной API_SH_KEY на сервере.'
        })
    import urllib.parse, urllib.request, urllib.error
    params = {'q': q, 'sort': 'rating' if sort == 'rating' else ('price' if sort == 'price' else 'score'), 'raw': '0'}
    if max_price is not None: params['price_max'] = str(max_price)
    url = 'https://api.api.sh/ozon/v1/search?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'x-api-key': api_key, 'Accept': 'application/json', 'User-Agent': 'OzonHunter/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            payload = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', 'replace')[:500]
        if exc.code in (401, 402, 403):
            raise HTTPException(status_code=502, detail='Поставщик данных отклонил запрос. Проверь API key и доступные кредиты.')
        raise HTTPException(status_code=502, detail=f'Поставщик Ozon временно вернул ошибку ({exc.code}).')
    except Exception:
        raise HTTPException(status_code=502, detail='Не удалось связаться с поставщиком данных. Попробуй ещё раз позже.')
    candidates = payload.get('items') or payload.get('products') or payload.get('results') or payload.get('data') or []
    if isinstance(candidates, dict):
        candidates = candidates.get('items') or candidates.get('products') or candidates.get('results') or []
    found = []
    for item in candidates if isinstance(candidates, list) else []:
        if not isinstance(item, dict): continue
        p = normalize_search_product(item)
        if not p or not is_allowed_product(p['name'], p['category']): continue
        if not query_relevant(q, p): continue
        if p['rating'] is None or p['rating'] < min_rating: continue
        if size and size.upper() not in p.get('sizes', []): continue
        score, coverage = calc_score({**p, 'seller_verified': False, 'median_price': None})
        review_count = max(0, p['reviews'] or 0)
        adjusted_rating = ((review_count / (review_count + 50)) * p['rating'] +
                           (50 / (review_count + 50)) * 4.3)
        quality_score = round((adjusted_rating / 5) * 80 + min(20, __import__('math').log10(review_count + 1) * 5), 2)
        p.update({'id': p['external_id'], 'seller_verified': False, 'median_price': None,
                  'hunter_score': score, 'quality_score': quality_score,
                  'adjusted_rating': round(adjusted_rating, 3), 'data_coverage': coverage})
        found.append(p)
    found.sort(key=lambda x: x['price'] if sort == 'price' else (x['rating'] or 0, x['reviews'] or 0) if sort == 'rating' else (x['quality_score'], x['rating'] or 0, x['reviews'] or 0), reverse=(sort != 'price'))
    return {'items': found[:limit], 'total': len(found), 'query': q,
            'source': 'API.SH / Ozon search', 'fetched_at': payload.get('fetched_at'), 'size_filter': size,
            'cached': payload.get('cached'), 'credits_used': payload.get('credits_used')}

@app.get('/api/health')
def health():
    return {'ok': True, 'service': 'ozon-hunter-api', 'version': '1.0.0'}
@app.get('/api/products')
def products(q: Optional[str] = None, category: Optional[str] = None,
            min_rating: float = Query(0, ge=0, le=5), max_price: Optional[float] = Query(None, gt=0),
            sort: str = 'score', limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    sql = 'SELECT * FROM products WHERE 1=1'; args = []
    if q:
        sql += ' AND (name LIKE ? OR category LIKE ? OR seller LIKE ?)'; term = f'%{q}%'; args += [term, term, term]
    if category and category != 'Все': sql += ' AND category=?'; args.append(category)
    if min_rating: sql += ' AND rating >= ?'; args.append(min_rating)
    if max_price is not None: sql += ' AND price <= ?'; args.append(max_price)
    with db() as c: rows = [row_out(r) for r in c.execute(sql, args).fetchall()]
    if sort == 'price': rows.sort(key=lambda x: x['price'])
    elif sort == 'rating': rows.sort(key=lambda x: x['rating'] if x['rating'] is not None else -1, reverse=True)
    elif sort == 'reviews': rows.sort(key=lambda x: x['reviews'] if x['reviews'] is not None else -1, reverse=True)
    else: rows.sort(key=lambda x: x['hunter_score'], reverse=True)
    return {'items': rows[offset:offset+limit], 'total': len(rows), 'limit': limit, 'offset': offset}
@app.post('/api/admin/import')
def import_products(body: ImportBody, x_admin_token: str = Header(default='')):
    if not ADMIN_TOKEN or not secrets.compare_digest(x_admin_token, ADMIN_TOKEN):
        raise HTTPException(status_code=401, detail='Admin token is missing or invalid')
    now = datetime.now(timezone.utc).isoformat()
    count = 0
    with db() as c:
        for p in body.products:
            data = p.model_dump()
            if not is_allowed_product(data['name'], data['category']): continue
            if data['url'] and not (data['url'].startswith('https://www.ozon.ru/') or data['url'].startswith('https://ozon.ru/')):
                data['url'] = None
            external_id = data['external_id'] or (data['url'] or f"{data['name']}|{data['seller'] or ''}")
            c.execute('''INSERT INTO products(external_id,name,category,price,rating,reviews,seller,seller_verified,median_price,url,image_url,source,checked_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(external_id) DO UPDATE SET
            name=excluded.name,category=excluded.category,price=excluded.price,rating=excluded.rating,reviews=excluded.reviews,
            seller=excluded.seller,seller_verified=excluded.seller_verified,median_price=excluded.median_price,url=excluded.url,
            image_url=excluded.image_url,source=excluded.source,checked_at=excluded.checked_at,updated_at=excluded.updated_at''',
            (external_id,data['name'],data['category'],data['price'],data['rating'],data['reviews'],data['seller'],int(data['seller_verified']),data['median_price'],data['url'],data['image_url'],data['source'],data['checked_at'] or now,now))
            count += 1
    return {'ok': True, 'upserted': count, 'skipped_by_safety_filter': len(body.products) - count}
@app.get('/api/categories')
def categories():
    with db() as c: values = [r[0] for r in c.execute('SELECT DISTINCT category FROM products ORDER BY category') if is_allowed_product('', r[0])]
    return {'items': ['Все'] + values}
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')
@app.get('/')
def index(): return FileResponse(BASE / 'static' / 'index.html')
