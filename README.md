# Govt Portal Notice Watcher

`targets.json` ke portals ko check karta hai aur naye notice/vacancy/result
links Telegram par bhejta hai.

## Setup (GitHub Actions)
1. Naya **public** repo banao (private mein free minutes kam padte hain) aur ye saari files push karo.
2. Repo > Settings > Secrets and variables > Actions mein do secrets jodo:
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
3. Actions tab > "Govt Portal Notice Watcher" > **Run workflow** (pehli run mein sirf
   links save hote hain, alert nahi aata).
4. Logs kholkar dekho kitne portals `[ERROR]` de rahe hain. Agar aadhe se zyada fail hain,
   to GitHub ke servers (US) ko in sites ne block kiya hai. Tab script ko India ki kisi
   machine par chalao (cron / Raspberry Pi / VPS).

## Local test
    pip install -r requirements.txt
    python watcher.py --dry-run     # Telegram nahi bhejta, state save nahi karta

Asli run local par: `TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... python watcher.py`

## targets.json ke optional fields
| Field | Kaam |
|---|---|
| `enabled` | `false` karo to portal skip hoga |
| `include` | Default keywords ki jagah apni list (e.g. `["recruitment","advt"]`) |
| `exclude` | Default exclude list mein aur words jodta hai |
| `strip_query` | `true` ho to URL ka `?...` hissa ignore (jab session/random params hon) |
| `verify_ssl` | `false` sirf tab jab site ka certificate kharab ho |

Example:

    {"name": "RBI", "url": "https://...", "include": ["vacanc", "recruit"], "strip_query": true}

## Alerts ka behaviour
- 1 se 5 naye links: har link ka alag message.
- 6 se 40: ek summary message.
- 40 se zyada: warning (shayad site redesign hui), spam nahi.
- Koi portal lagataar 8 runs fail ho to ek "Watcher alert" aata hai.
