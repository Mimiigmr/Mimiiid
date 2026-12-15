# ID Finder Bot

## Pehle BotFather me
1. `/newbot` se bot banao, token copy karo.
2. `/setinline` on karo (inline mode ke liye).
3. `/setprivacy` me Disable karo agar group me bot ko sab messages dikhane hain (sirf `/id` ke liye zaroori nahi).
4. Apna Telegram user ID @userinfobot ya isi bot se nikaalo, wahi `OWNER_ID` hai.

## Local run
```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
export BOT_TOKEN="123456:ABC..."
export OWNER_ID="123456789"
python bot.py
```
Windows PowerShell: `$env:BOT_TOKEN="..."; $env:OWNER_ID="..."; python bot.py`

## Render pe deploy
1. Saari files GitHub repo me daalo (`bot.py`, `requirements.txt`, `render.yaml`).
2. Render > New > Blueprint > repo select karo.
3. `BOT_TOKEN` aur `OWNER_ID` Environment me daalo.
4. Free web service 15 min idle pe so jaati hai. Iske liye UptimeRobot se service URL ko har 5 min ping karo.
5. Free plan pe `bot.db` har restart pe reset ho jaata hai (users, favourites, queue). Permanent data chahiye to paid plan + disk lo aur `DB_PATH=/data/bot.db` set karo.

## Dhyan rakho
- Ek token ke saath sirf **ek** copy chalni chahiye, warna `Conflict` error aata hai.
- Token kabhi GitHub pe mat daalo (`.env` ignore ho chuka hai `.gitignore` me).
- Force-join ke liye bot ko us channel me admin banao.
