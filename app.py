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
