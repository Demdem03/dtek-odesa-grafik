# Графік відключень ДТЕК Одеса → Telegram

Кожні 5 хв бере з dtek-oem.com.ua графік по **всіх групах (1.1–6.2)**, і щойно він змінюється
або з'являється графік на завтра — малює таблицю PNG і постить у канал.
У підписі вказано, в яких групах змінився графік.

## Встановлення (Ubuntu/Debian VPS)

```bash
sudo useradd -m -s /bin/bash dtek
sudo mkdir -p /opt/dtek-grafik && sudo chown dtek: /opt/dtek-grafik
# скопіюй файли проєкту в /opt/dtek-grafik
sudo -u dtek bash -c '
cd /opt/dtek-grafik
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python -m playwright install chromium
cp env.example .env'
sudo /opt/dtek-grafik/venv/bin/python -m playwright install-deps chromium
nano /opt/dtek-grafik/.env    # токен бота, канал
```

## Перевірка

```bash
cd /opt/dtek-grafik
venv/bin/python grafik.py --render-only   # намалює out/grafik_YYYY-MM-DD.png, нічого не шле
venv/bin/python grafik.py --once          # одна перевірка + відправка, якщо є зміни
```

Перший запуск лише запам'ятовує поточний графік і нічого не шле
(щоб не дублювати пост). Щоб відправити одразу — `SEND_ON_START=1`.

## Постійна робота

```bash
sudo cp dtek-grafik.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dtek-grafik
journalctl -u dtek-grafik -f
```

## Якщо не пускає антибот

- Найкраще — VPS з **українським IP**.
- Спробуй браузер з вікном: `HEADLESS=0` і запуск через `xvfb-run -a venv/bin/python grafik.py`
  (`sudo apt install xvfb`, у service-файлі допиши `xvfb-run -a` перед python).
- Профіль браузера з cookies зберігається в `.browser-profile/`, тож пройдена перевірка запам'ятовується.

## Як це працює

На сторінці https://www.dtek-oem.com.ua/ua/shutdowns в коді є `DisconSchedule.fact`:
`data → {timestamp дня → {GPV1.1 → {"1".."24" → yes|no|first|second}}}` + `update` (час оновлення).
Година `"1"` = 00-01, `"24"` = 23-24. `first` = немає світла перші 30 хв, `second` = другі 30 хв.
Якщо ДТЕК змінить структуру сторінки — правити треба лише `extract_fact()`.
