# 🩺 Shifa AI

WhatsApp-native, multi-agent emergency triage, transport dispatch and hospital ER pre-alert, built to save the Golden Hour.
Prototype for the **Create AI Agents Championship** (Dubai Chamber), category **Best Societal AI Agent**.

## Agents
| Agent | What it does |
|---|---|
| 1. Patient Triage Agent | Understands Urdu, Roman Urdu and English (text or voice note) and sets the risk level: **Critical / High / Routine**. Gives safe first-aid steps. |
| 2. Logistics & Transport Agent | Finds the nearest ER and the nearest ambulance or ride partner, with an ETA. *Simulated in the prototype.* |
| 3. ER Pre-Alert Agent | Sends a live alert to the hospital dashboard before the patient arrives. |

## How the agent is designed (championship framework)
- **Goal:** get the patient safe first aid, transport and a prepared ER as fast as possible.
- **Tools & permissions:** Gemini (triage), hospital and fleet lookup, ER dashboard. Bookings are simulated, so the agent makes no real bookings and takes no payments.
- **Human approval #1:** nothing is dispatched until the patient or a bystander replies **HAAN / YES**.
- **Human approval #2:** ER staff must **Accept**, **Divert** (ER full) or **Close** each alert.
- **Checks:**
  - Every emergency reply starts with "call **998**".
  - Red-flag keywords set a minimum risk level that the LLM cannot lower.
  - Low-confidence answers are moved up one risk level.
  - Medicine names and doses are removed from replies.
  - Every reply ends with a disclaimer.
- **Privacy:** sessions, alerts and the audit log are encrypted with AES-256-GCM. Phone numbers are stored only inside encrypted records, and patients are identified by an HMAC pseudonym.

## Run locally
```bash
pip install -r requirements.txt
uvicorn app:app --reload
```
- `http://localhost:8000/chat` is the patient chat, a WhatsApp simulator.
- `http://localhost:8000/dashboard` is the hospital ER dashboard (live).

Without `GEMINI_API_KEY` the app uses a rule-based triage engine, so the demo works offline.

## Deploy on Render (free)
1. Upload `app.py`, `requirements.txt`, `render.yaml` and `README.md` to a new GitHub repo.
2. In Render, go to **New → Blueprint** and select the repo. Render reads `render.yaml`.
3. Fill in `GEMINI_API_KEY` (free key from https://aistudio.google.com/apikey). The Twilio variables are optional.
4. Click Deploy. You get a URL like `https://shifa-ai.onrender.com`.

## Connect real WhatsApp (Twilio sandbox, optional)
1. In the Twilio console, go to **Messaging → Try it out → WhatsApp sandbox** and join the sandbox from your phone.
2. Set "When a message comes in" to `https://<your-render-url>/whatsapp` (POST).
3. In Render, set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `PUBLIC_BASE_URL=https://<your-render-url>`. Setting `PUBLIC_BASE_URL` turns on Twilio signature checking.

Voice notes, location sharing and ER-confirmation messages all work over WhatsApp.

## Environment variables
| Name | Purpose |
|---|---|
| `GEMINI_API_KEY` | Gemini key for LLM triage and voice notes. If empty, rule-based triage is used. |
| `GEMINI_MODEL` | Model name. Default `gemini-2.5-flash`. |
| `EMERGENCY_NUMBER` | Emergency number shown in replies. Default `998` (UAE ambulance). Use `1122` for Pakistan. |
| `SHIFA_ENC_KEY` | Encryption key. Render generates it automatically. |
| `DASHBOARD_PIN` | Optional. Protects the dashboard; open it as `/dashboard?pin=XXXX`. |
| `TWILIO_*`, `PUBLIC_BASE_URL` | WhatsApp integration. |

## Prototype limits (roadmap)
- The transport fleet and hospital coordinates are demo data. The next step is partnerships with ambulance fleets and the InDrive/Uber business APIs.
- The prototype stores data in SQLite. Production would use PostgreSQL with data kept in the UAE, following UAE health-data rules.
- Shifa AI is **not a doctor** and does not replace emergency services.
