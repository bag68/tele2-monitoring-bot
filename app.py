import time
import json
import base64
import os
import asyncio
import threading
import requests
from datetime import datetime, timedelta
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from flask import Flask, jsonify, request
from flask_cors import CORS
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes, CallbackQueryHandler
from telegram.constants import ParseMode

# ==================== КОНФИГУРАЦИЯ ====================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "YOUR_ADMIN_CHAT_ID")
API_TOKEN = os.environ.get("API_TOKEN", "your-secret-api-token-12345")
WEB_APP_URL = os.environ.get("WEB_APP_URL", "http://localhost:5000")
API_BASE_URL = os.environ.get("WEB_APP_URL", "http://localhost:5000")

LOT_FILE = "lots.json"

# ==================== НАСТРОЙКА CHROME DRIVER ====================
chrome_options = Options()
chrome_options.add_argument("--headless=new")
chrome_options.add_argument("--disable-gpu")
chrome_options.add_argument("--no-sandbox")
chrome_options.add_argument("--window-size=1920,1080")
chrome_options.add_argument("--disable-dev-shm-usage")

# Для Railway добавляем специальные настройки
if "RAILWAY" in os.environ:
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--remote-debugging-port=9222")
    chrome_options.binary_location = "/usr/bin/google-chrome-stable"

chrome_options.set_capability("goog:loggingPrefs", {"performance": "ALL"})


def get_driver():
    """Функция для получения драйвера с обработкой ошибок"""
    try:
        return webdriver.Chrome(options=chrome_options)
    except Exception as e:
        print(f"❌ Ошибка инициализации драйвера: {e}")
        return None


driver = get_driver()

# ==================== FLASK API SERVER ====================
app = Flask(__name__)
CORS(app)


def translate_status(status):
    """Перевод статуса на русский"""
    status_translations = {
        'active': 'Активный',
        'bought': 'Куплен',
        'expired': 'Истек',
        'cancelled': 'Отменен'
    }
    return status_translations.get(status, status)


def format_date(date_string):
    """Форматирование даты в русский формат"""
    if not date_string:
        return ""
    try:
        date_obj = datetime.fromisoformat(date_string.replace('Z', '+00:00'))
        return date_obj.strftime("%d.%m.%Y %H:%M")
    except:
        return date_string


def parse_lot_data(lot):
    """Парсинг данных лота для таблицы"""
    if not lot:
        return {}

    volume = lot.get('volume', {})
    cost = lot.get('cost', {})

    # Получаем полный ID лота
    full_id = str(lot.get('id', ''))
    short_id = full_id[:9] + "..." if len(full_id) > 9 else full_id

    # Определяем номинал
    if volume:
        value = volume.get('value', '')
        uom = volume.get('uom', '')
        nominal = f"{value} {uom}"
    else:
        nominal = "N/A"

    # Определяем дату сгорания для проверки
    expiration_date = None
    if lot.get('expirationDate'):
        try:
            expiration_date = datetime.fromisoformat(lot.get('expirationDate').replace('Z', '+00:00'))
        except:
            pass

    # Определяем дату покупки
    purchase_date = ""
    if lot.get('status') == 'bought':
        status_change_date = lot.get('statusChangeDate', '')
        if status_change_date:
            try:
                purchase_date = datetime.fromisoformat(status_change_date.replace('Z', '+00:00')).strftime("%Y-%m-%d")
            except:
                purchase_date = datetime.now().strftime("%Y-%m-%d")

    return {
        'id': short_id,
        'full_id': full_id,
        'status': translate_status(lot.get('status', '')),
        'nominal': nominal,
        'price': f"{cost.get('amount', 0)} {cost.get('currency', '')}",
        'expiration': format_date(lot.get('expirationDate', '')),
        'expiration_date': expiration_date.isoformat() if expiration_date else '',
        'changed': format_date(lot.get('statusChangeDate', '')),
        'created': format_date(lot.get('creationDate', '')),
        'name': lot.get('seller', {}).get('name', ''),
        'amount': cost.get('amount', 0),
        'original_status': lot.get('status', ''),
        'url': f"https://tele2.ru/exchange/lots/{full_id}",
        'purchase_date': purchase_date,
        'is_expiring_soon': False,
        'is_expired': expiration_date.date() < datetime.now().date() if expiration_date else False
    }


def load_lot_file():
    """Загрузка данных о лотах из файла"""
    if os.path.exists(LOT_FILE):
        try:
            with open(LOT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return {"active": data, "bought": []}
                return data
        except Exception as e:
            print(f"❌ Ошибка загрузки файла: {e}")
    return {"active": [], "bought": []}


def save_lot_file(lots):
    """Сохранение данных о лотах в файл"""
    try:
        with open(LOT_FILE, "w", encoding="utf-8") as f:
            json.dump(lots, f, indent=2, ensure_ascii=False)
        return True
    except Exception as e:
        print(f"❌ Ошибка сохранения файла: {e}")
        return False


def generate_web_app_data():
    """Генерация данных для Web App"""
    lots_data = load_lot_file()

    web_app_data = {
        "active_lots": [],
        "bought_lots": [],
        "stats": {
            "active_count": 0,
            "active_sum": 0,
            "bought_count": 0,
            "bought_sum": 0
        },
        "last_updated": datetime.now().isoformat(),
        "expiring_soon_count": 0
    }

    # Обрабатываем активные лоты
    for lot_entry in lots_data.get('active', []):
        if isinstance(lot_entry, dict) and 'lot' in lot_entry:
            lot_data = parse_lot_data(lot_entry['lot'])
            if lot_data:
                # Проверяем сгорание
                if lot_data.get('expiration_date'):
                    exp_date = datetime.fromisoformat(lot_data['expiration_date'])
                    time_until_expiry = exp_date - datetime.now()

                    if time_until_expiry <= timedelta(hours=24):
                        lot_data['is_expiring_soon'] = True
                        web_app_data["expiring_soon_count"] += 1

                web_app_data["active_lots"].append(lot_data)
                web_app_data["stats"]["active_count"] += 1
                web_app_data["stats"]["active_sum"] += lot_data.get('amount', 0)

    # Обрабатываем купленные лоты
    for lot_entry in lots_data.get('bought', []):
        if isinstance(lot_entry, dict) and 'lot' in lot_entry:
            lot_data = parse_lot_data(lot_entry['lot'])
            if lot_data:
                web_app_data["bought_lots"].append(lot_data)
                web_app_data["stats"]["bought_count"] += 1
                web_app_data["stats"]["bought_sum"] += lot_data.get('amount', 0)

    return web_app_data


def check_expiring_lots():
    """Проверка лотов, которые скоро сгорят"""
    lots_data = load_lot_file()
    expiring_lots = []
    now = datetime.now()

    for lot_entry in lots_data.get('active', []):
        if isinstance(lot_entry, dict) and 'lot' in lot_entry:
            lot = lot_entry['lot']
            expiration_date = lot.get('expirationDate')
            if expiration_date:
                try:
                    exp_date = datetime.fromisoformat(expiration_date.replace('Z', '+00:00'))
                    time_until_expiry = exp_date - now

                    # Если до сгорания осталось менее 4 часов
                    if timedelta(hours=0) < time_until_expiry <= timedelta(hours=4):
                        lot_data = parse_lot_data(lot)
                        expiring_lots.append(lot_data)
                except:
                    continue

    return expiring_lots


# ==================== FLASK ROUTES ====================
@app.route('/api/lots', methods=['GET'])
def get_lots():
    """Получение данных о лотах"""
    try:
        data = generate_web_app_data()
        return jsonify({
            "success": True,
            "data": data,
            "timestamp": datetime.now().isoformat()
        })
    except Exception as e:
        print(f"❌ Ошибка получения лотов: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/lots/stats', methods=['GET'])
def get_stats():
    """Получение статистики"""
    try:
        data = generate_web_app_data()
        return jsonify({
            "success": True,
            "stats": data["stats"],
            "timestamp": datetime.now().isoformat()
        })
    except Exception as e:
        print(f"❌ Ошибка получения статистики: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/admin/update', methods=['POST'])
def admin_update():
    """Принудительное обновление данных"""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    token = auth_header.split(' ')[1]
    if token != API_TOKEN:
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    try:
        data = generate_web_app_data()
        return jsonify({
            "success": True,
            "message": "Data updated successfully",
            "data": data
        })
    except Exception as e:
        print(f"❌ Ошибка обновления: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/health', methods=['GET'])
def health_check():
    """Проверка здоровья API"""
    return jsonify({
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "version": "1.0.0"
    })


@app.route('/')
def serve_web_app():
    """Главная страница Web App"""
    html_content = create_web_app_html()
    return html_content


def create_web_app_html():
    """Создание HTML для Web App"""
    return """
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Мониторинг лотов Tele2</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <style>
            * {
                box-sizing: border-box;
                margin: 0;
                padding: 0;
            }
            body {
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                background: #f5f6fa;
                color: #333;
                line-height: 1.4;
            }
            .app-container {
                max-width: 100%;
                padding: 12px;
            }
            .header {
                background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                color: white;
                padding: 15px;
                border-radius: 12px;
                margin-bottom: 15px;
                text-align: center;
                box-shadow: 0 4px 12px rgba(102, 126, 234, 0.3);
            }
            .header h1 {
                font-size: 18px;
                margin-bottom: 8px;
                font-weight: 600;
            }
            .controls {
                display: flex;
                gap: 8px;
                justify-content: center;
                margin-top: 10px;
            }
            .btn {
                background: rgba(255, 255, 255, 0.2);
                border: 1px solid rgba(255, 255, 255, 0.3);
                color: white;
                padding: 6px 12px;
                border-radius: 20px;
                cursor: pointer;
                font-size: 12px;
                backdrop-filter: blur(10px);
            }
            .tabs {
                display: flex;
                background: white;
                border-radius: 12px;
                padding: 4px;
                margin-bottom: 15px;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1);
            }
            .tab {
                flex: 1;
                padding: 10px;
                text-align: center;
                cursor: pointer;
                border: none;
                background: transparent;
                font-weight: 500;
                font-size: 13px;
                border-radius: 8px;
                transition: all 0.3s ease;
            }
            .tab.active {
                background: #667eea;
                color: white;
                box-shadow: 0 2px 6px rgba(102, 126, 234, 0.3);
            }
            .content {
                background: white;
                border-radius: 12px;
                padding: 15px;
                margin-bottom: 15px;
                box-shadow: 0 2px 8px rgba(0,0,0,0.1);
            }
            .tab-content {
                display: none;
            }
            .tab-content.active {
                display: block;
            }
            .section-title {
                font-size: 14px;
                font-weight: 600;
                margin-bottom: 12px;
                color: #2c3e50;
                display: flex;
                align-items: center;
                gap: 6px;
            }
            .table-container {
                overflow-x: auto;
                margin: 0 -15px;
                padding: 0 15px;
            }
            .table {
                width: 100%;
                border-collapse: collapse;
                font-size: 12px;
                min-width: 700px;
            }
            .table th {
                background: #f8f9fa;
                color: #667eea;
                padding: 10px 6px;
                text-align: left;
                font-weight: 600;
                border-bottom: 2px solid #e9ecef;
                white-space: nowrap;
            }
            .table td {
                padding: 8px 6px;
                border-bottom: 1px solid #e9ecef;
                white-space: nowrap;
            }
            .table tr:last-child td {
                border-bottom: none;
            }
            .table tr:hover {
                background: #f8f9fa;
            }
            .status-active {
                color: #27ae60;
                font-weight: 600;
                font-size: 11px;
            }
            .status-bought {
                color: #e74c3c;
                font-weight: 600;
                font-size: 11px;
            }
            .expiring-soon {
                background-color: #fff3cd !important;
                border-left: 4px solid #ffc107;
            }
            .expiring-soon td {
                font-weight: 600;
            }
            .expired {
                background-color: #f8d7da !important;
                border-left: 4px solid #dc3545;
            }
            .expired td {
                color: #721c24;
                font-weight: 600;
            }
            .id-copy {
                color: #667eea;
                cursor: pointer;
                font-weight: 600;
                padding: 2px 4px;
                border-radius: 4px;
                transition: background 0.2s;
            }
            .id-copy:hover {
                background: #f0f3ff;
            }
            .stats-grid {
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 10px;
                margin-bottom: 15px;
            }
            .stat-card {
                background: #f8f9fa;
                padding: 12px;
                border-radius: 8px;
                text-align: center;
                border-left: 4px solid #667eea;
            }
            .stat-card.warning {
                border-left-color: #ffc107;
                background: #fff3cd;
            }
            .stat-card.danger {
                border-left-color: #dc3545;
                background: #f8d7da;
            }
            .stat-value {
                font-size: 16px;
                font-weight: 700;
                color: #2c3e50;
                margin-bottom: 2px;
            }
            .stat-label {
                font-size: 11px;
                color: #7f8c8d;
            }
            .profit-section {
                background: linear-gradient(135deg, #e8f5e8, #d4edda);
                padding: 15px;
                border-radius: 8px;
                margin-top: 15px;
                border: 1px solid #c3e6cb;
            }
            .profit-title {
                font-size: 13px;
                font-weight: 600;
                color: #155724;
                margin-bottom: 8px;
                text-align: center;
            }
            .profit-value {
                font-size: 20px;
                font-weight: 700;
                color: #155724;
                text-align: center;
                margin: 8px 0;
            }
            .profit-formula {
                font-size: 11px;
                color: #155724;
                text-align: center;
                opacity: 0.8;
            }
            .redemption-input-section {
                background: #fff3cd;
                padding: 12px;
                border-radius: 8px;
                margin: 15px 0;
                border: 1px solid #ffeaa7;
            }
            .input-group {
                display: flex;
                gap: 8px;
                align-items: center;
            }
            .redemption-input {
                flex: 1;
                padding: 8px 12px;
                border: 1px solid #ddd;
                border-radius: 6px;
                font-size: 14px;
                background: white;
            }
            .save-btn {
                background: #667eea;
                color: white;
                border: none;
                padding: 8px 16px;
                border-radius: 6px;
                cursor: pointer;
                font-size: 12px;
                font-weight: 600;
            }
            .daily-stats {
                background: #e3f2fd;
                padding: 12px;
                border-radius: 8px;
                margin-top: 15px;
                border: 1px solid #bbdefb;
            }
            .daily-stats-title {
                font-size: 13px;
                font-weight: 600;
                color: #1565c0;
                margin-bottom: 8px;
                display: flex;
                align-items: center;
                gap: 6px;
            }
            .daily-stats-grid {
                display: grid;
                grid-template-columns: 1fr 1fr;
                gap: 8px;
            }
            .daily-stat {
                background: rgba(255, 255, 255, 0.7);
                padding: 8px;
                border-radius: 6px;
                text-align: center;
            }
            .daily-stat-value {
                font-size: 14px;
                font-weight: 700;
                color: #1976d2;
            }
            .daily-stat-label {
                font-size: 10px;
                color: #546e7a;
            }
            .notification {
                position: fixed;
                top: 50%;
                left: 50%;
                transform: translate(-50%, -50%);
                background: rgba(0, 0, 0, 0.9);
                color: white;
                padding: 12px 20px;
                border-radius: 8px;
                z-index: 1000;
                font-size: 14px;
                display: none;
                backdrop-filter: blur(10px);
            }
            .empty-state {
                text-align: center;
                padding: 30px 20px;
                color: #7f8c8d;
            }
            .empty-state-icon {
                font-size: 40px;
                margin-bottom: 10px;
                opacity: 0.5;
            }
            .loading-spinner {
                display: inline-block;
                width: 20px;
                height: 20px;
                border: 3px solid #f3f3f3;
                border-top: 3px solid #667eea;
                border-radius: 50%;
                animation: spin 1s linear infinite;
                margin-right: 8px;
            }
            @keyframes spin {
                0% { transform: rotate(0deg); }
                100% { transform: rotate(360deg); }
            }
            .api-status {
                position: fixed;
                top: 10px;
                right: 10px;
                padding: 5px 10px;
                border-radius: 15px;
                font-size: 10px;
                font-weight: 600;
                z-index: 1001;
            }
            .api-status.connected {
                background: #d4edda;
                color: #155724;
                border: 1px solid #c3e6cb;
            }
            .api-status.error {
                background: #f8d7da;
                color: #721c24;
                border: 1px solid #f5c6cb;
            }
            .warning-badge {
                background: #fff3cd;
                color: #856404;
                padding: 4px 8px;
                border-radius: 12px;
                font-size: 10px;
                font-weight: 600;
                margin-left: 8px;
            }
            .danger-badge {
                background: #f8d7da;
                color: #721c24;
                padding: 4px 8px;
                border-radius: 12px;
                font-size: 10px;
                font-weight: 600;
                margin-left: 8px;
            }
        </style>
    </head>
    <body>
        <div class="api-status" id="apiStatus">🔌 Подключение...</div>
        <div class="notification" id="copyNotification">✅ Ссылка скопирована в буфер</div>

        <div class="app-container">
            <div class="header">
                <h1>📊 Мониторинг лотов Tele2</h1>
                <div class="controls">
                    <button class="btn" onclick="loadDataFromAPI()">🔄 Обновить данные</button>
                    <button class="btn" onclick="showTab('stats')">📈 Статистика</button>
                </div>
            </div>

            <div class="tabs">
                <button class="tab active" onclick="showTab('active')">Активные</button>
                <button class="tab" onclick="showTab('bought')">История</button>
                <button class="tab" onclick="showTab('stats')">Отчет</button>
            </div>

            <div class="content">
                <!-- Вкладка Активные -->
                <div id="active-tab" class="tab-content active">
                    <div class="section-title">
                        🟢 Активные лоты 
                        <span id="expiring-badge" class="warning-badge" style="display: none;">0 скоро сгорят</span>
                    </div>
                    <div class="table-container">
                        <div id="active-table-container">
                            <div class="empty-state">
                                <div class="loading-spinner"></div>
                                <div>Загрузка данных...</div>
                            </div>
                        </div>
                    </div>

                    <div class="daily-stats">
                        <div class="daily-stats-title">📊 Сегодняшняя статистика</div>
                        <div class="daily-stats-grid">
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="today-active-count">0</div>
                                <div class="daily-stat-label">Активных лотов</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="today-active-sum">0 руб</div>
                                <div class="daily-stat-label">Сумма активных</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="today-bought-count">0</div>
                                <div class="daily-stat-label">Куплено сегодня</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="today-bought-sum">0 руб</div>
                                <div class="daily-stat-label">Сумма купленных</div>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Вкладка Купленные -->
                <div id="bought-tab" class="tab-content">
                    <div class="section-title">🔴 История покупок</div>
                    <div class="table-container">
                        <div id="bought-table-container">
                            <div class="empty-state">
                                <div class="loading-spinner"></div>
                                <div>Загрузка данных...</div>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Вкладка Статистика -->
                <div id="stats-tab" class="tab-content">
                    <div class="section-title">📈 Финансовый отчет</div>

                    <div class="stats-grid">
                        <div class="stat-card">
                            <div class="stat-value" id="total-active-count">0</div>
                            <div class="stat-label">Всего активных</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="total-active-sum">0 руб</div>
                            <div class="stat-label">Сумма активных</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="total-bought-count">0</div>
                            <div class="stat-label">Всего куплено</div>
                        </div>
                        <div class="stat-card">
                            <div class="stat-value" id="total-bought-sum">0 руб</div>
                            <div class="stat-label">Сумма купленных</div>
                        </div>
                    </div>

                    <div class="stats-grid" id="warning-stats" style="display: none;">
                        <div class="stat-card warning">
                            <div class="stat-value" id="expiring-count">0</div>
                            <div class="stat-label">Сгорят скоро</div>
                        </div>
                        <div class="stat-card danger">
                            <div class="stat-value" id="expired-count">0</div>
                            <div class="stat-label">Просрочены</div>
                        </div>
                    </div>

                    <div class="redemption-input-section">
                        <div style="font-size: 12px; color: #856404; margin-bottom: 8px; font-weight: 600;">
                            💰 Процент выкупа для расчета прибыли
                        </div>
                        <div class="input-group">
                            <input type="number" id="redemption-percent" class="redemption-input" 
                                   min="0" max="100" value="0" placeholder="Введите % выкупа">
                            <button class="save-btn" onclick="saveRedemptionRate()">Сохранить</button>
                        </div>
                        <div style="font-size: 10px; color: #856404; margin-top: 6px;">
                            Прибыль = (Сумма купленных × % выкупа) / 100
                        </div>
                    </div>

                    <div class="profit-section">
                        <div class="profit-title">🎯 Расчетная прибыль</div>
                        <div class="profit-value" id="profit-amount">0 руб</div>
                        <div class="profit-formula" id="profit-formula">
                            На основе текущего процента выкупа
                        </div>
                    </div>

                    <div class="daily-stats">
                        <div class="daily-stats-title">📅 Операции за сегодня</div>
                        <div class="daily-stats-grid">
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="stats-today-active-count">0</div>
                                <div class="daily-stat-label">Активных</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="stats-today-active-sum">0 руб</div>
                                <div class="daily-stat-label">Сумма активных</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="stats-today-bought-count">0</div>
                                <div class="daily-stat-label">Куплено</div>
                            </div>
                            <div class="daily-stat">
                                <div class="daily-stat-value" id="stats-today-bought-sum">0 руб</div>
                                <div class="daily-stat-label">Сумма купленных</div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <script>
            const API_BASE_URL = window.location.origin;
            let appData = null;
            let currentRedemptionRate = 0;

            async function apiRequest(endpoint, options = {}) {
                const url = `${API_BASE_URL}${endpoint}`;

                try {
                    const response = await fetch(url, {
                        headers: {
                            'Content-Type': 'application/json',
                            ...options.headers
                        },
                        ...options
                    });

                    if (!response.ok) {
                        throw new Error(`HTTP error! status: ${response.status}`);
                    }

                    return await response.json();
                } catch (error) {
                    console.error(`API request failed: ${error}`);
                    updateApiStatus('error', `Ошибка: ${error.message}`);
                    throw error;
                }
            }

            async function loadDataFromAPI() {
                updateApiStatus('loading', 'Загрузка данных...');

                try {
                    const result = await apiRequest('/api/lots');

                    if (result.success) {
                        appData = result.data;
                        renderTabData('active');
                        updateStats();
                        updateTodayStats();
                        updateWarningStats();
                        document.getElementById('update-time').textContent = new Date().toLocaleString('ru-RU');
                        updateApiStatus('connected', 'Данные обновлены');
                        showNotification('✅ Данные успешно загружены');

                        localStorage.setItem('tele2_lots_data', JSON.stringify(appData));
                    } else {
                        throw new Error(result.error || 'Unknown API error');
                    }
                } catch (error) {
                    const savedData = localStorage.getItem('tele2_lots_data');
                    if (savedData) {
                        appData = JSON.parse(savedData);
                        renderTabData('active');
                        updateStats();
                        updateTodayStats();
                        updateWarningStats();
                        updateApiStatus('connected', 'Локальные данные');
                        showNotification('⚠️ Используются локальные данные');
                    } else {
                        showEmptyState();
                        updateApiStatus('error', 'Нет данных');
                    }
                }
            }

            function updateWarningStats() {
                if (!appData) return;

                let expiringSoonCount = 0;
                let expiredCount = 0;

                appData.active_lots.forEach(lot => {
                    if (lot.is_expiring_soon) expiringSoonCount++;
                    if (lot.is_expired) expiredCount++;
                });

                if (expiringSoonCount > 0 || expiredCount > 0) {
                    document.getElementById('warning-stats').style.display = 'grid';
                    document.getElementById('expiring-count').textContent = expiringSoonCount;
                    document.getElementById('expired-count').textContent = expiredCount;

                    const expiringBadge = document.getElementById('expiring-badge');
                    if (expiringSoonCount > 0) {
                        expiringBadge.textContent = `${expiringSoonCount} скоро сгорят`;
                        expiringBadge.style.display = 'inline';
                    } else {
                        expiringBadge.style.display = 'none';
                    }
                } else {
                    document.getElementById('warning-stats').style.display = 'none';
                    document.getElementById('expiring-badge').style.display = 'none';
                }
            }

            function updateApiStatus(status, message = '') {
                const statusElement = document.getElementById('apiStatus');
                statusElement.className = `api-status ${status}`;

                const messages = {
                    'loading': '🔌 Подключение...',
                    'connected': '✅ Подключено',
                    'error': '❌ Ошибка связи'
                };

                statusElement.textContent = message || messages[status] || '';
            }

            function showTab(tabName) {
                document.querySelectorAll('.tab-content').forEach(tab => {
                    tab.classList.remove('active');
                });

                document.querySelectorAll('.tab').forEach(tab => {
                    tab.classList.remove('active');
                });

                document.getElementById(tabName + '-tab').classList.add('active');
                event.target.classList.add('active');

                if (appData) {
                    renderTabData(tabName);
                }
            }

            function renderTabData(tabName) {
                switch(tabName) {
                    case 'active':
                        renderTable('active-table-container', appData.active_lots);
                        updateTodayStats();
                        updateWarningStats();
                        break;
                    case 'bought':
                        renderTable('bought-table-container', appData.bought_lots);
                        break;
                    case 'stats':
                        updateStats();
                        updateTodayStats();
                        updateWarningStats();
                        break;
                }
            }

            function updateStats() {
                if (!appData) return;

                document.getElementById('total-active-count').textContent = appData.stats.active_count;
                document.getElementById('total-active-sum').textContent = appData.stats.active_sum + ' руб';
                document.getElementById('total-bought-count').textContent = appData.stats.bought_count;
                document.getElementById('total-bought-sum').textContent = appData.stats.bought_sum + ' руб';

                calculateProfit();
            }

            function updateTodayStats() {
                if (!appData) return;

                const today = new Date().toISOString().split('T')[0];
                const todayBoughtLots = appData.bought_lots.filter(lot => lot.purchase_date === today);
                const todayBoughtCount = todayBoughtLots.length;
                const todayBoughtSum = todayBoughtLots.reduce((sum, lot) => sum + (lot.amount || 0), 0);

                document.getElementById('today-active-count').textContent = appData.stats.active_count;
                document.getElementById('today-active-sum').textContent = appData.stats.active_sum + ' руб';
                document.getElementById('today-bought-count').textContent = todayBoughtCount;
                document.getElementById('today-bought-sum').textContent = todayBoughtSum + ' руб';

                document.getElementById('stats-today-active-count').textContent = appData.stats.active_count;
                document.getElementById('stats-today-active-sum').textContent = appData.stats.active_sum + ' руб';
                document.getElementById('stats-today-bought-count').textContent = todayBoughtCount;
                document.getElementById('stats-today-bought-sum').textContent = todayBoughtSum + ' руб';
            }

            function calculateProfit() {
                if (!appData) return;

                const redemptionRate = currentRedemptionRate;
                const boughtSum = appData.stats.bought_sum;
                const profit = (boughtSum * redemptionRate) / 100;

                document.getElementById('profit-amount').textContent = profit.toFixed(2) + ' руб';
                document.getElementById('profit-formula').textContent = 
                    `На основе ${redemptionRate}% от ${boughtSum} руб`;
            }

            function saveRedemptionRate() {
                const input = document.getElementById('redemption-percent');
                const rate = parseFloat(input.value);

                if (!isNaN(rate) && rate >= 0 && rate <= 100) {
                    currentRedemptionRate = rate;
                    localStorage.setItem('redemption_rate', rate.toString());
                    calculateProfit();
                    showNotification('Процент выкупа сохранен: ' + rate + '%');
                } else {
                    showNotification('Введите корректный процент (0-100)');
                }
            }

            function copyToClipboard(text) {
                navigator.clipboard.writeText(text).then(() => {
                    showNotification('Ссылка скопирована в буфер');
                }).catch(() => {
                    const textArea = document.createElement('textarea');
                    textArea.value = text;
                    document.body.appendChild(textArea);
                    textArea.select();
                    document.execCommand('copy');
                    document.body.removeChild(textArea);
                    showNotification('Ссылка скопирована в буфер');
                });
            }

            function showNotification(message) {
                const notification = document.getElementById('copyNotification');
                notification.textContent = message;
                notification.style.display = 'block';
                setTimeout(() => {
                    notification.style.display = 'none';
                }, 2000);
            }

            function renderTable(containerId, lots) {
                const container = document.getElementById(containerId);

                if (!lots || lots.length === 0) {
                    container.innerHTML = `
                        <div class="empty-state">
                            <div class="empty-state-icon">${containerId.includes('active') ? '📋' : '🕒'}</div>
                            <div>${containerId.includes('active') ? 'Нет активных лотов' : 'Нет истории покупок'}</div>
                        </div>
                    `;
                    return;
                }

                let html = '<table class="table">';
                html += '<tr><th>ID</th><th>Статус</th><th>Номинал</th><th>Цена</th><th>Сгорание</th><th>Изменен</th><th>Продавец</th></tr>';

                lots.forEach(lot => {
                    const statusClass = lot.original_status === 'active' ? 'status-active' : 'status-bought';
                    const fullUrl = lot.url || `https://tele2.ru/exchange/lots/${lot.full_id || lot.id}`;

                    let rowClass = '';
                    if (lot.is_expired) {
                        rowClass = 'expired';
                    } else if (lot.is_expiring_soon) {
                        rowClass = 'expiring-soon';
                    }

                    html += `
                        <tr class="${rowClass}">
                            <td><span class="id-copy" onclick="copyToClipboard('${fullUrl}')" title="Нажмите чтобы скопировать ссылку">${lot.id}</span></td>
                            <td class="${statusClass}">${lot.status}</td>
                            <td>${lot.nominal}</td>
                            <td>${lot.price}</td>
                            <td>${lot.expiration}</td>
                            <td>${lot.changed}</td>
                            <td>${lot.name}</td>
                        </tr>
                    `;
                });

                html += '</table>';
                container.innerHTML = html;
            }

            function showEmptyState() {
                document.querySelectorAll('.empty-state').forEach(container => {
                    container.innerHTML = `
                        <div class="empty-state">
                            <div class="empty-state-icon">❌</div>
                            <div>Не удалось загрузить данные</div>
                            <div style="font-size: 11px; margin-top: 5px;">Проверьте подключение к интернету</div>
                        </div>
                    `;
                });
            }

            function loadData() {
                const savedRate = localStorage.getItem('redemption_rate');
                if (savedRate) {
                    currentRedemptionRate = parseFloat(savedRate);
                    document.getElementById('redemption-percent').value = currentRedemptionRate;
                }

                loadDataFromAPI();
            }

            document.addEventListener('DOMContentLoaded', function() {
                if (typeof Telegram !== 'undefined' && Telegram.WebApp) {
                    Telegram.WebApp.ready();
                    Telegram.WebApp.expand();
                }

                loadData();

                setInterval(loadDataFromAPI, 120000);
            });
        </script>
    </body>
    </html>
    """


# ==================== TELEGRAM BOT FUNCTIONS ====================
def _consume_performance_logs():
    if not driver:
        return []
    return driver.get_log("performance")


def _find_lot_response_in_logs(timeout=10):
    if not driver:
        return None

    deadline = time.time() + timeout
    while time.time() < deadline:
        logs = _consume_performance_logs()
        for entry in logs:
            try:
                msg = json.loads(entry["message"])["message"]
            except Exception:
                continue
            if msg.get("method") == "Network.responseReceived":
                params = msg.get("params", {})
                response = params.get("response", {})
                url = response.get("url", "")
                if "exchange/lots/search" in url:
                    request_id = params.get("requestId")
                    try:
                        body_data = driver.execute_cdp_cmd("Network.getResponseBody", {"requestId": request_id})
                        body_text = body_data.get("body", "")
                        if body_data.get("base64Encoded"):
                            body_text = base64.b64decode(body_text).decode("utf-8", errors="ignore")
                        try:
                            return json.loads(body_text)
                        except Exception:
                            return {"__raw_text": body_text}
                    except Exception:
                        pass
        time.sleep(0.25)
    return None


def get_lot(lot_url):
    """Получение данных лота по URL"""
    if not driver:
        return None

    try:
        driver.get(lot_url)
        lot_data = _find_lot_response_in_logs(timeout=10)
        if lot_data and "data" in lot_data:
            data = lot_data["data"]
            if isinstance(data, list) and data:
                return data[0]
            elif isinstance(data, dict):
                return data
    except Exception as e:
        print(f"❌ Ошибка при получении лота: {e}")
    return None


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    keyboard = [
        [InlineKeyboardButton("📊 Открыть веб-приложение", web_app=WebAppInfo(url=WEB_APP_URL))],
        [InlineKeyboardButton("➕ Добавить лоты", callback_data="add_lots")],
        [InlineKeyboardButton("📈 Статистика", callback_data="stats")]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "🤖 Бот мониторинга лотов Tele2\n\n"
        "Используйте кнопки ниже для управления:",
        reply_markup=reply_markup
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик нажатий на кнопки"""
    query = update.callback_query
    await query.answer()

    if query.data == "add_lots":
        await query.message.reply_text("📥 Отправьте ссылки на лоты через запятую или каждую с новой строки:")
        context.user_data['waiting_for_links'] = True

    elif query.data == "stats":
        lots_data = load_lot_file()
        active_count = len(lots_data.get('active', []))
        bought_count = len(lots_data.get('bought', []))
        active_sum = sum(lot.get('lot', {}).get('cost', {}).get('amount', 0) for lot in lots_data.get('active', []))
        bought_sum = sum(lot.get('lot', {}).get('cost', {}).get('amount', 0) for lot in lots_data.get('bought', []))

        # Проверяем сгорающие лоты
        expiring_lots = check_expiring_lots()

        stats_text = (
            f"📊 **Статистика лотов**\n\n"
            f"🟢 Активных лотов: {active_count} на сумму {active_sum} руб\n"
            f"🔴 Купленных лотов: {bought_count} на сумму {bought_sum} руб\n"
            f"💰 Общая сумма: {active_sum + bought_sum} руб\n"
        )

        if expiring_lots:
            stats_text += f"⚠️ **Сгорят скоро: {len(expiring_lots)} лотов**\n"

        stats_text += f"\n⏰ Обновлено: {datetime.now().strftime('%d.%m.%Y %H:%M')}"

        await query.message.reply_text(stats_text, parse_mode=ParseMode.MARKDOWN)


async def add_lots_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    await update.message.reply_text("📥 Отправьте ссылки на лоты через запятую или каждую с новой строки:")
    context.user_data['waiting_for_links'] = True


async def handle_links_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get('waiting_for_links'):
        return

    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    text = update.message.text
    links = [link.strip() for link in text.replace('\n', ',').split(',') if link.strip()]

    lots_data = load_lot_file()
    added_count = 0

    all_lots = lots_data.get('active', []) + lots_data.get('bought', [])

    for link in links:
        if not any(lot.get('url') == link for lot in all_lots):
            await update.message.reply_text(f"🔄 Получаю данные для: {link}")
            lot = get_lot(link)
            if lot:
                lots_data['active'].append({"url": link, "lot": lot})
                added_count += 1

                lot_data = parse_lot_data(lot)
                await update.message.reply_text(
                    f"✅ Лот добавлен!\n"
                    f"ID: {lot_data['id']}\n"
                    f"Статус: {lot_data['status']}\n"
                    f"Номинал: {lot_data['nominal']}\n"
                    f"Цена: {lot_data['price']}\n"
                    f"Продавец: {lot_data['name']}"
                )
            else:
                await update.message.reply_text(f"❌ Не удалось получить данные: {link}")
        else:
            await update.message.reply_text(f"⚠️ Лот уже в списке: {link}")

    if added_count > 0:
        save_lot_file(lots_data)

    context.user_data['waiting_for_links'] = False

    keyboard = [
        [InlineKeyboardButton("📊 Открыть веб-приложение", web_app=WebAppInfo(url=WEB_APP_URL))]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        f"✅ Готово! Добавлено {added_count} новых лотов\n"
        "Откройте веб-приложение для просмотра:",
        reply_markup=reply_markup
    )


async def daily_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    await update.message.reply_text("📊 Введите процент выкупа (число от 0 до 100):")
    context.user_data['waiting_for_percent'] = True


async def handle_percent_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get('waiting_for_percent'):
        return

    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    try:
        percent = float(update.message.text)
        if 0 <= percent <= 100:
            lots_data = load_lot_file()
            all_lots = lots_data.get('active', []) + lots_data.get('bought', [])

            # Расчет заработка
            bought_today = [
                lot for lot in all_lots
                if lot.get('lot', {}).get('status') == 'bought'
                   and datetime.now().date() == datetime.fromisoformat(
                    lot['lot'].get('statusChangeDate', '')[:10]).date()
            ]

            total_cost = sum([
                lot['lot']['cost']['amount']
                for lot in bought_today
                if lot['lot'].get('cost')
            ])

            earnings = total_cost * (percent / 100)

            report = (
                f"📈 **Ежедневный отчет**\n\n"
                f"📅 Дата: {datetime.now().strftime('%d.%m.%Y')}\n"
                f"🛒 Куплено лотов: {len(bought_today)}\n"
                f"💰 Общая стоимость: {total_cost} руб\n"
                f"📊 Процент выкупа: {percent}%\n"
                f"💵 Заработок: {earnings:.2f} руб\n\n"
                f"⏰ Сформировано: {datetime.now().strftime('%H:%M')}"
            )

            await update.message.reply_text(report, parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text("❌ Процент должен быть от 0 до 100")
    except ValueError:
        await update.message.reply_text("❌ Введите корректное число")

    context.user_data['waiting_for_percent'] = False


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ADMIN_CHAT_ID:
        await update.message.reply_text("⛔ Доступ запрещен")
        return

    help_text = (
        "🤖 **БОТ МОНИТОРИНГА ЛОТОВ TELE2**\n\n"
        "📊 **Web App** - красивый интерфейс для просмотра лотов\n"
        "➕ **Добавление** - отправьте ссылки на лоты\n"
        "📈 **Отчеты** - ежедневная статистика и расчет заработка\n"
        "🔄 **Автообновление** - купленные лоты перемещаются в историю\n"
        "⚠️ **Уведомления** - предупреждения о скором сгорании лотов\n\n"
        "**Команды:**\n"
        "/start - Главное меню\n"
        "/add - Добавить лоты\n"
        "/report - Сформировать отчет\n"
        "/help - Справка"
    )

    keyboard = [
        [InlineKeyboardButton("📊 Открыть Web App", web_app=WebAppInfo(url=WEB_APP_URL))]
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(help_text, parse_mode=ParseMode.MARKDOWN, reply_markup=reply_markup)


# ==================== ФОНОВЫЕ ЗАДАЧИ ====================
async def check_expiring_notifications(context: ContextTypes.DEFAULT_TYPE):
    """Проверка сгорающих лотов и отправка уведомлений"""
    try:
        expiring_lots = check_expiring_lots()

        if expiring_lots:
            bot = context.bot
            message = "⚠️ **СРОЧНОЕ УВЕДОМЛЕНИЕ**\n\n"
            message += f"Следующие лоты сгорят в течение 4 часов:\n\n"

            for i, lot in enumerate(expiring_lots, 1):
                message += f"{i}. 🆔 {lot['id']}\n"
                message += f"   💰 {lot['price']} | {lot['nominal']}\n"
                message += f"   🕒 Сгорает: {lot['expiration']}\n"
                message += f"   👤 Продавец: {lot['name']}\n\n"

            await bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=message,
                parse_mode=ParseMode.MARKDOWN
            )
            print(f"✅ Отправлено уведомление о {len(expiring_lots)} сгорающих лотов")
    except Exception as e:
        print(f"❌ Ошибка проверки сгорающих лотов: {e}")


async def daily_cleanup(context: ContextTypes.DEFAULT_TYPE):
    """Ежедневная очистка и обновление таблицы"""
    try:
        lots_data = load_lot_file()

        # Перемещаем купленные лоты в историю
        active_lots = []
        moved_count = 0

        for lot in lots_data.get('active', []):
            if lot.get('lot', {}).get('status') == 'bought':
                lots_data['bought'].append(lot)
                moved_count += 1
            else:
                active_lots.append(lot)

        lots_data['active'] = active_lots
        save_lot_file(lots_data)

        # Уведомление администратору
        bot = context.bot
        keyboard = [
            [InlineKeyboardButton("📊 Открыть веб-приложение", web_app=WebAppInfo(url=WEB_APP_URL))]
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)

        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=f"🔄 Таблица лотов обновлена. Перемещено {moved_count} купленных лотов в историю.\n"
                 "Откройте веб-приложение для просмотра:",
            reply_markup=reply_markup
        )
    except Exception as e:
        print(f"❌ Ошибка в daily_cleanup: {e}")


async def ask_daily_redemption(context: ContextTypes.DEFAULT_TYPE):
    """Ежедневный запрос процента выкупа"""
    try:
        bot = context.bot
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text="📈 **ЕЖЕДНЕВНЫЙ ОТЧЕТ**\n\n"
                 "Какой процент выкупа за сегодня? (введите число от 0 до 100)\n"
                 "Используйте команду /report для формирования отчета.",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        print(f"❌ Ошибка в ask_daily_redemption: {e}")


async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработчик ошибок"""
    print(f"❌ Ошибка: {context.error}")
    if update and update.effective_chat:
        await update.effective_chat.send_message("⚠️ Произошла ошибка. Попробуйте еще раз.")


def run_flask_app():
    """Запуск Flask приложения в отдельном потоке"""
    print("🚀 Запуск Flask API сервера...")
    port = int(os.environ.get("PORT", 5000))
    print(f"📡 Запуск сервера на порту: {port}")
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)


# ==================== ОСНОВНАЯ ФУНКЦИЯ ====================
def main():
    """Основная функция запуска системы"""
    if not driver:
        print("❌ Не удалось инициализировать Chrome драйвер")
        return

    # Запускаем Flask в отдельном потоке
    flask_thread = threading.Thread(target=run_flask_app, daemon=True)
    flask_thread.start()

    print("⏳ Ожидаем запуск API сервера...")
    time.sleep(3)  # Даем время Flask запуститься

    try:
        # Создаем приложение бота
        application = Application.builder().token(TELEGRAM_TOKEN).build()

        # Добавляем обработчики команд
        application.add_handler(CommandHandler("start", start_command))
        application.add_handler(CommandHandler("add", add_lots_command))
        application.add_handler(CommandHandler("report", daily_report_command))
        application.add_handler(CommandHandler("help", help_command))

        # Добавляем обработчики сообщений
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_links_message))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_percent_message))

        # Добавляем обработчик кнопок
        application.add_handler(CallbackQueryHandler(button_handler))

        # Добавляем обработчик ошибок
        application.add_error_handler(error_handler)

        # Настраиваем ежедневные задачи
        job_queue = application.job_queue

        # Ежедневная очистка в 23:59
        job_queue.run_daily(daily_cleanup, time=datetime.strptime("23:59", "%H:%M").time())

        # Ежедневный запрос процента в 18:00
        job_queue.run_daily(ask_daily_redemption, time=datetime.strptime("18:00", "%H:%M").time())

        # Проверка сгорающих лотов каждые 30 минут
        job_queue.run_repeating(check_expiring_notifications, interval=1800, first=10)

        print("=" * 50)
        print("🤖 СИСТЕМА МОНИТОРИНГА ЛОТОВ TELE2")
        print("=" * 50)
        print("✅ Бот запущен")
        print(f"✅ API сервер запущен на порту: {os.environ.get('PORT', 5000)}")
        print(f"✅ Web App доступен по адресу: {WEB_APP_URL}")
        print("✅ Проверка сгорающих лотов активна")
        print("⏰ Ежедневные задачи настроены")
        print("=" * 50)

        # Запускаем бота
        application.run_polling()

    except Exception as e:
        print(f"❌ Ошибка запуска бота: {e}")
    finally:
        if driver:
            driver.quit()


if __name__ == "__main__":
    main()