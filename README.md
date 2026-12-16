# Ozon Hunter

Адаптивный каталог для анализа товаров по цене, рейтингу, отзывам и полноте данных.

## Статус данных
Каталог изначально пустой. Приложение не подставляет демонстрационные товары и не заявляет о сканировании всего Ozon. Для реального наполнения нужен разрешённый API или партнёрский фид.

## Развёртывание Railway
- Python 3.12+
- `pip install -r requirements.txt`
- `uvicorn app:app --host 0.0.0.0 --port $PORT`
- Healthcheck: `/api/health`
- Persistent volume: `/data`
- Variables: `DATABASE_PATH=/data/hunter.db`, `ADMIN_TOKEN` (длинный секрет)

## API
- `GET /api/health`
- `GET /api/products`
- `GET /api/categories`
- `POST /api/admin/import` с заголовком `X-Admin-Token`

Секреты хранить только в переменных окружения, не в HTML или Git.
