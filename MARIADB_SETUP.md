# MariaDB setup

The live application uses MariaDB at `127.0.0.1`. The MariaDB root password is
used once by `setup_mariadb.py` and is never stored.

For an existing installation upgrading to encrypted exchange credentials, run:

```bash
sudo mariadb position_control < add_exchange_connections.sql
```

Fresh installations created with `setup_mariadb.py` include this table
automatically.

## 1. Install Python dependencies

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 2. Create the database, schema, and restricted user

```powershell
.\.venv\Scripts\python.exe setup_mariadb.py
```

Defaults:

```text
server:        127.0.0.1:3306
database:      position_control
app account:   position_app@127.0.0.1
configuration: .env
```

The script:

1. prompts for the MariaDB `root` password using a hidden prompt;
2. creates the `position_control` database with `utf8mb4`;
3. creates all application tables and indexes;
4. creates or rotates the password for `position_app@127.0.0.1`;
5. grants only `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on
   `position_control.*`;
6. writes the generated application credentials to `.env`.

The root password is not written to disk.

Custom names can be supplied:

```powershell
.\.venv\Scripts\python.exe setup_mariadb.py `
  --host 127.0.0.1 `
  --port 3306 `
  --root-user root `
  --database position_control `
  --app-user position_app `
  --app-host 127.0.0.1
```

## 3. Verify MariaDB

```powershell
.\.venv\Scripts\python.exe check_mariadb.py
```

## 4. Configure login email

Edit `.env` and set `APP_STORAGE_SECRET`, `APP_BASE_URL`, and the SMTP values.
Test SMTP separately:

```powershell
.\.venv\Scripts\python.exe smtp_diagnostics.py
```

## 5. Start the dashboard

```powershell
.\.venv\Scripts\python.exe dashboard.py
```

Open `http://127.0.0.1:8080/login`.

## Migrating the previous file-backed release

For all users from `data/auth.sqlite3` and `data/users/*`:

```powershell
.\.venv\Scripts\python.exe migrate_file_storage_to_mariadb.py
```

For a single legacy `trade_db.json`:

```powershell
.\.venv\Scripts\python.exe migrate_legacy_user.py user@example.com
```

Migration leaves the source files untouched.

## Telegram migration for an existing database

Before deploying the Telegram-enabled release:

```bash
sudo mariadb position_control < add_telegram_tables.sql
```

Then configure `TELEGRAM_BOT_TOKEN` and `TELEGRAM_BOT_USERNAME` in `.env` and
run:

```bash
.venv/bin/python telegram_diagnostics.py
```


## Price alert migration

For an existing database after adding Telegram price-level alerts:

```bash
sudo mariadb position_control < add_price_alerts.sql
```
