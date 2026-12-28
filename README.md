# 🩺 Shifa AI

WhatsApp-native, multi-agent emergency triage, transport dispatch and hospital ER pre-alert, built to save the Golden Hour.
Prototype for the **Create AI Agents Championship** (Dubai Chamber), category **Best Societal AI Agent**.
It works in **🇦🇪 UAE** and **🇵🇰 Pakistan**.

## Agents
| Agent | What it does |
|---|---|
| 1. Patient Triage Agent | Understands Urdu, Roman Urdu and English (text or voice note) and sets the risk level: **Critical / High / Routine**. Gives safe first-aid steps. |
| 2. Logistics & Transport Agent | Works out the country from the patient's location or phone code. It shows that country's ambulance number and the 3 nearest emergency hospitals, then picks the nearest ambulance or ride partner with an ETA. *Transport is simulated in the prototype.* |
| 3. ER Pre-Alert Agent | Sends a live alert to the hospital dashboard before the patient arrives. |

## How the agent is designed (championship framework)
- **Goal:** get the patient safe first aid, transport and a prepared ER as fast as possible.
- **Tools & permissions:** Gemini (triage), hospital and fleet lookup, ER dashboard. Bookings are simulated, so the agent makes no real bookings and takes no payments.
- **Human approval #1:** nothing is dispatched until the patient or a bystander replies **HAAN / YES**.
- **Human approval #2:** ER staff must **Accept**, **Divert** (ER full) or **Close** each alert.
- **Checks:**
  - Every emergency reply starts with the right emergency number: **998** in the UAE, **1122** in Pakistan.
  - Red-flag keywords set a minimum risk level that the LLM cannot lower.
  - Low-confidence answers are moved up one risk level.
  - Medicine names and doses are removed from replies.
  - Every reply ends with a disclaimer.
- **Privacy:** sessions, alerts and the audit log are encrypted with AES-256-GCM. Phone numbers are stored only inside encrypted records, and patients are identified by an HMAC pseudonym.

## Voice notes 🎤
- **WhatsApp:** the patient sends a normal voice note. Gemini writes out what was said (Urdu, Punjabi, Pashto, Sindhi and Arabic come out as Roman Urdu), the reply starts with "🎤 Aapne kaha: …", and the case then goes through the same triage. A voice "haan" or a spoken area name also works.
- **Web chat (`/chat`):** tap 🎤, speak, then tap again to send (up to 60 seconds). The recording is sent as a WAV file to Gemini.
- **Without `GEMINI_API_KEY`:** the web chat uses the browser's own speech-to-text (Chrome / Android, Urdu `ur-PK`), so the demo still works. WhatsApp voice notes need the Gemini key.

## Countries supported
| Country | How it is detected | Ambulance number | Other helplines | Cities with hospital data |
|---|---|---|---|---|
| 🇦🇪 UAE | location inside the UAE, or a +971 phone number | **998** | Police 999 · Civil Defence 997 | Dubai, Sharjah, Abu Dhabi |
| 🇵🇰 Pakistan | location inside Pakistan, or a +92 phone number | **1122** (Rescue) | Edhi 115 · Chhipa 1020 · Aman/SIEHS 1021 (Karachi) | Karachi, Lahore, Islamabad, Rawalpindi, Peshawar, Quetta, Faisalabad, Multan, Hyderabad |

If the country is not known yet, replies show both numbers: "998 (UAE) / 1122 (Pakistan)".
Send **HOSPITAL**, or share your location, to see the nearest emergency hospitals.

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

## Connect real WhatsApp: Meta WhatsApp Cloud API (recommended, free)
The test number's verification code arrives **on WhatsApp**, so this works with Pakistani numbers.
1. Go to developers.facebook.com, log in with Facebook, and choose **My Apps → Create App** with the use case "Connect with customers through WhatsApp".
2. Open **WhatsApp → API Setup**:
   - Copy the **Temporary access token** and the **Phone number ID**.
   - Under **To**, add your own WhatsApp number. The verification code arrives on WhatsApp.
   - Click **Send message** so the hello_world message reaches your phone.
3. Open **WhatsApp → Configuration → Webhook → Edit**:
   - Callback URL: `https://<your-render-url>/meta-webhook`
   - Verify token: `shifa-verify`
   - Click **Verify and save**, then under **Webhook fields** subscribe to **messages**.
4. In Render, set `META_WA_TOKEN`, `META_PHONE_NUMBER_ID` and `META_VERIFY_TOKEN=shifa-verify`. `META_APP_SECRET` (App settings → Basic) is optional and turns on signature checking.
5. Reply to the test number on WhatsApp with text, a voice note or a location.

The temporary token expires after 24 hours. For a permanent token, go to Business Settings → System users → Add, assign the app, then **Generate token** with `whatsapp_business_messaging` and `whatsapp_business_management`.

## Connect real WhatsApp: Twilio sandbox (alternative)
1. In the Twilio console, go to **Messaging → Try it out → WhatsApp sandbox** and join the sandbox from your phone.
2. Set "When a message comes in" to `https://<your-render-url>/whatsapp` (POST).
3. In Render, set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` and `PUBLIC_BASE_URL=https://<your-render-url>`. Setting `PUBLIC_BASE_URL` turns on Twilio signature checking.

Voice notes, location sharing and ER-confirmation messages all work over WhatsApp.

## Environment variables
| Name | Purpose |
|---|---|
| `GEMINI_API_KEY` | Gemini key for LLM triage and voice notes. If empty, rule-based triage is used. |
| `GEMINI_MODEL` | Model name. Default `gemini-2.5-flash`. |
| `DEFAULT_REGION` | Optional. `AE` or `PK`, used when the country can't be detected (for example in the web chat before a location is shared). |
| `SHIFA_ENC_KEY` | Encryption key. Render generates it automatically. |
| `DASHBOARD_PIN` | Optional. Protects the dashboard; open it as `/dashboard?pin=XXXX`. |
| `META_WA_TOKEN`, `META_PHONE_NUMBER_ID`, `META_VERIFY_TOKEN`, `META_APP_SECRET` | Meta WhatsApp Cloud API integration. |
| `TWILIO_*`, `PUBLIC_BASE_URL` | Twilio WhatsApp integration (alternative). |

## Prototype limits (roadmap)
- The transport fleet and hospital coordinates are demo data (approximate). The next step is partnerships with ambulance fleets and the InDrive/Uber business APIs.
- The prototype stores data in SQLite. Production would use PostgreSQL with data kept in the UAE, following UAE health-data rules.
- Shifa AI is **not a doctor** and does not replace emergency services.
