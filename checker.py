import argparse
import csv
import json
import logging
import os
import smtplib
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from email.message import EmailMessage
import requests
import schedule
from requests.exceptions import RequestException, Timeout, ConnectionError


changes_logger = logging.getLogger('status_changes')
changes_logger.setLevel(logging.INFO)

log_formatter = logging.Formatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

fh = logging.FileHandler('status_changes.log', encoding='utf-8')
fh.setFormatter(log_formatter)
changes_logger.addHandler(fh)

ch = logging.StreamHandler()
ch.setFormatter(log_formatter)
changes_logger.addHandler(ch)


def normalize_url(url: str) -> str:
    """Решение проблемы MissingSchema: добавляет https://, если схема не указана."""
    url = url.strip()
    if not url:
        return ""
    if not url.startswith('http://') and not url.startswith('https://'):
        url = 'https://' + url
    return url

def load_urls(file_path: str, cli_urls: list) -> list:
    """Загружает URL из файла и/или аргументов командной строки (База 1.a)."""
    urls = set() 
    
    if cli_urls:
        urls.update(normalize_url(u) for u in cli_urls if normalize_url(u))
        
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            for line in f:
                norm_url = normalize_url(line)
                if norm_url:
                    urls.add(norm_url)
                    
    return list(urls)

def load_history(file_path: str) -> dict:
    """Безопасно читает JSON истории (решает проблему FileNotFoundError при первом запуске)."""
    if not os.path.exists(file_path):
        return {}
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except json.JSONDecodeError:
        return {}

def save_history(file_path: str, data: dict):
    """Сохраняет текущие статусы в JSON."""
    with open(file_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=4, ensure_ascii=False)

def send_email_alert(url: str, old_status: str, new_status: str):
    """
    Доп. задание 4: Отправка email-уведомления при смене статуса.
    """
    #  НАСТРОЙКИ SMTP не стал вставлять настоящие данные
    SMTP_SERVER = "smtp.gmail.com"
    SMTP_PORT = 587
    SENDER_EMAIL = "your_email@gmail.com"  
    SENDER_PASSWORD = "your_app_password"  
    RECEIVER_EMAIL = "receiver_email@example.com" 

    # Если настройки не заполнены (режим заглушки), просто выходим
    if SENDER_EMAIL == "your_email@gmail.com":
        return

    try:
        msg = EmailMessage()
        msg['Subject'] = f"🚨 Uptime Monitor: {url} is {new_status}!"
        msg['From'] = SENDER_EMAIL
        msg['To'] = RECEIVER_EMAIL
        
        body = (f"Внимание!\n\n"
                f"Статус сайта {url} изменился.\n"
                f"Предыдущий статус: {old_status}\n"
                f"Текущий статус: {new_status}\n\n"
                f"Пожалуйста, проверьте сервер.")
        msg.set_content(body)

        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:
            server.starttls()
            server.login(SENDER_EMAIL, SENDER_PASSWORD)
            server.send_message(msg)
            
        print(f"📧 Email-уведомление отправлено на {RECEIVER_EMAIL}")
        
    except Exception as e:
        print(f"❌ Ошибка отправки email: {e}")




def check_single_url(url: str, timeout: int) -> dict:
    """Проверяет доступность одного URL. Возвращает словарь с результатами."""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    result = {
        'URL': url,
        'StatusCode': None,
        'ResponseTimeMs': 0.0,
        'Status': 'DOWN',
        'Timestamp': timestamp,
        'error': None
    }

    try:
        response = requests.head(url, timeout=timeout, allow_redirects=True)
        
        if response.status_code == 405:
            response = requests.get(url, timeout=timeout, allow_redirects=True)

        result['StatusCode'] = response.status_code
        result['ResponseTimeMs'] = round(response.elapsed.total_seconds() * 1000, 2)
        
        if 200 <= response.status_code < 300:
            result['Status'] = 'UP'
        else:
            result['Status'] = 'DOWN'

    except Timeout:
        result['error'] = 'Timeout'
        result['ResponseTimeMs'] = round(timeout * 1000, 2)
    except ConnectionError:
        result['error'] = 'ConnectionError (DNS/Refused)'
    except RequestException as e:
        result['error'] = str(e)

    return result



def process_and_log_results(results: list, history_file: str, csv_file: str):
    """Записывает в CSV, выводит в консоль, обновляет JSON и триггерит алерты."""
    
    csv_results = [{k: v for k, v in res.items() if k != 'error'} for res in results]

    file_exists = os.path.isfile(csv_file) and os.path.getsize(csv_file) > 0
    with open(csv_file, 'a', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=['URL', 'StatusCode', 'ResponseTimeMs', 'Status', 'Timestamp'])
        if not file_exists:
            writer.writeheader()
        writer.writerows(csv_results)

    history = load_history(history_file)
    new_history = {}

    for res in results:
        url = res['URL']
        current_status = res['Status']
        new_history[url] = current_status

        status_icon = "✅" if current_status == 'UP' else "❌"
        code_str = str(res['StatusCode']) if res['StatusCode'] else 'ERR'
        print(f"{status_icon} {url:<40} | Code: {code_str:<4} | "
              f"Time: {res['ResponseTimeMs']:<8} ms | Status: {current_status}")

        if url in history:
            prev_status = history[url]
            if prev_status != current_status:
                alert_msg = f"ALERT: Status of {url} changed from {prev_status} to {current_status}."
                changes_logger.warning(alert_msg)
                
                send_email_alert(url, prev_status, current_status)
        else:
            changes_logger.info(f"Initial check for {url}: {current_status}")

    save_history(history_file, new_history)



def run_check_cycle(urls: list, timeout: int, history_file: str, csv_file: str):
    """Запускает проверку всех URL параллельно для экономии времени."""
    print(f"\n--- Начало проверки {len(urls)} сайтов (Таймаут: {timeout}с) ---")
    start_time = time.time()
    
    results = []

    with ThreadPoolExecutor(max_workers=min(20, len(urls))) as executor:
        future_to_url = {executor.submit(check_single_url, url, timeout): url for url in urls}
        for future in as_completed(future_to_url):
            results.append(future.result())

    process_and_log_results(results, history_file, csv_file)
    
    elapsed_total = round(time.time() - start_time, 2)
    print(f"--- Проверка завершена за {elapsed_total} сек. ---\n")


def main():
    parser = argparse.ArgumentParser(description="Монитор доступности веб-сайтов")
    parser.add_argument('urls', nargs='*', help='Список URL для проверки (опционально)')
    parser.add_argument('--file', default='urls.txt', help='Путь к файлу со списком URL')
    parser.add_argument('--timeout', type=int, default=5, help='Таймаут в секундах (по умолчанию: 5)')
    parser.add_argument('--log-file', default='availability_log.csv', help='Имя CSV файла для логов')
    parser.add_argument('--history-file', default='status_history.json', help='Имя JSON файла для истории')
    parser.add_argument('--interval', type=int, default=0, help='Интервал проверки в минутах (0 = однократный запуск)')
    
    args = parser.parse_args()

    urls = load_urls(args.file, args.urls)
    if not urls:
        print("Ошибка: Не найдено ни одного URL. Укажите их в файле urls.txt или передайте аргументами.")
        return

    if args.interval <= 0:
        run_check_cycle(urls, args.timeout, args.history_file, args.log_file)
        return

    
    run_check_cycle(urls, args.timeout, args.history_file, args.log_file)
    
    schedule.every(args.interval).minutes.do(
        run_check_cycle, 
        urls=urls, 
        timeout=args.timeout, 
        history_file=args.history_file, 
        csv_file=args.log_file
    )
    
    print(f"\n⏱️ Расписание установлено: проверка каждые {args.interval} мин. (Ctrl+C для выхода)")
    
    try:
        while True:
            schedule.run_pending()
            
            time.sleep(1) 
            
    except KeyboardInterrupt:
        print("\n🛑 Мониторинг остановлен пользователем.")


if __name__ == '__main__':
    main()