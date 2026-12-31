# KrakenSDR 3-Station VHF/UHF Direction Finding & ATAK Fusion System

ระบบดักรับและคำนวณหาพิกัดแหล่งกำเนิดสัญญาณวิทยุย่าน **VHF (136–174 MHz)** และ **UHF (400–470 MHz)** แบบกระจาย **3 สถานี** โดยใช้ **KrakenSDR** เชื่อมต่อกันเข้าสู่เซิร์ฟเวอร์กลาง และส่งผลเป้าหมาย เส้นมุมทิศ (LOB) และวงรีความคลาดเคลื่อน (95% Error Ellipse) แสดงผลแบบเรียลไทม์ใน **ATAK / WinTAK / TAK Server**

> **เอกสารประกอบโครงการ (ภาษาไทย):**
> - **คู่มือติดตั้งและใช้งานภาคสนามฉบับสมบูรณ์:** [docs/MANUAL_TH.md](docs/MANUAL_TH.md)
> - **เอกสารเสนอโครงการสำหรับผู้บังคับบัญชา (Executive Proposal):** [docs/EXECUTIVE_PROPOSAL_TH.md](docs/EXECUTIVE_PROPOSAL_TH.md)

---

## สถาปัตยกรรมระบบ (Architecture)

```
┌─────────────────────────┐   ┌─────────────────────────┐   ┌─────────────────────────┐
│ Station 1 (Fixed/Mobile)│   │ Station 2 (Fixed/Mobile)│   │ Station 3 (Fixed/Mobile)│
│ KrakenSDR + krakensdr_doa│   │ KrakenSDR + krakensdr_doa│   │ KrakenSDR + krakensdr_doa│
│ + Edge Agent (WS/GPS)   │   │ + Edge Agent (WS/GPS)   │   │ + Edge Agent (WS/GPS)   │
└───────────┬─────────────┘   └───────────┬─────────────┘   └───────────┬─────────────┘
            │       LAN / 4G-5G / WireGuard / Tailscale (WebSocket)     │
            └─────────────────────────────┼─────────────────────────────┘
                                          ▼
                   ┌──────────────────────────────────────────────┐
                   │        Central Fusion Server (FastAPI)       │
                   │  • Stansfield WLS + Nonlinear Angular MLE    │
                   │  • 3-Station Outlier Rejection (Multipath)   │
                   │  • 95% Error Ellipse, CEP & GDOP             │
                   │  • Sync VHF/UHF Frequency & UCA Spacing      │
                   │  • Tactical Web Dashboard + SQLite/GeoJSON   │
                   └──────────────────────┬───────────────────────┘
                                          │ Cursor on Target (CoT 2.0 XML)
                   ┌──────────────────────┼───────────────────────┐
                   ▼                      ▼                       ▼
         UDP Multicast (Mesh)     UDP Unicast (Direct)    TAK Server (TCP/TLS)
         239.2.3.1:6969           ATAK Tablet IP:4242     OpenTAK / FreeTAK / Official
```

---

## การติดตั้งและเริ่มต้นใช้งาน (Quick Start)

### 1. ติดตั้งบนเครื่องเซิร์ฟเวอร์กลาง (Central Server)

* **วิธีที่ A — สคริปต์ติดตั้ง 1 คำสั่ง (Ubuntu/Debian + `systemd` + Chrony อัตโนมัติ):**
  ```bash
  sudo bash deploy/install_server.sh
  ```
* **วิธีที่ B — Docker Compose:**
  ```bash
  cp config/server.example.yaml config/server.yaml
  docker compose up -d --build
  ```
* **วิธีที่ C — รันแบบ Manual (Python venv):**
  ```bash
  python3 -m venv .venv && source .venv/bin/activate
  pip install -r requirements.txt
  uvicorn kraken_df.server.app:app --host 0.0.0.0 --port 8080
  ```

เปิดเบราว์เซอร์ไปที่ `http://<SERVER_IP>:8080`
- สามารถกด **Start Sim** (3 สถานี) หรือ **Test 1-Kraken Sim** (รถวิ่ง 1 สถานี) เพื่อทดสอบการตัดพิกัดและส่งแพ็กเก็ต **ATAK CoT XML** ได้ทันทีโดยไม่ต้องต่อฮาร์ดแวร์จริง

### 2. ติดตั้งบนสถานี KrakenSDR (Raspberry Pi / Orange Pi / Mini PC)

* **สคริปต์ติดตั้ง 1 คำสั่ง (ตั้ง `station.yaml` + GPS/Chrony + `systemd` อัตโนมัติ):**
  ```bash
  sudo bash deploy/install_pi.sh \
    --station-id kraken-1 --callsign DF-ALPHA \
    --server-ip <CENTRAL_SERVER_IP> \
    --mode fixed --lat 13.7563 --lon 100.5018 \
    --gps-mode pps --gps-device /dev/ttyAMA0 --pps-gpio 18
  ```

### 3. เครื่องมือเตรียมความพร้อมภาคสนาม (Offline Map & Pre-Flight Check)

```bash
# ดาวน์โหลดแผนที่ออฟไลน์ (.mbtiles) ใช้ได้ทั้ง Web Dashboard และแอป ATAK
python tools/download_mbtiles.py --preset bangkok --radius-km 15 --min-zoom 10 --max-zoom 14 --source carto-dark

# ตรวจเช็คความพร้อมทั้งระบบก่อนออกสนาม (Dependencies, Disk, Temp, Chrony/GPS, TAK Certs, MBTiles)
python tools/preflight_check.py --mode all --server-url http://127.0.0.1:8080
```

---

## ข้อควรรู้ด้านสายอากาศย่าน VHF & UHF (UCA Spacing)

KrakenSDR ใช้สายอากาศแบบวงกลม 5 ต้น (**Uniform Circular Array - UCA**) ซึ่งระยะห่างระหว่างเสาที่เหมาะสมคือประมาณ `0.30λ – 0.45λ` (ต้องไม่เกิน `0.5λ` เพื่อหลีกเลี่ยง Spatial Aliasing):

| ย่านความถี่ | ความถี่ตัวอย่าง | ความยาวคลื่น (λ) | ระยะห่างระหว่างเสา UCA แนะนำ (~0.38λ) |
| :--- | :---: | :---: | :---: |
| **VHF** | 145.000 MHz | 2.07 m | ~0.78 m |
| **VHF High** | 168.275 MHz | 1.78 m | ~0.68 m |
| **UHF** | 433.920 MHz | 0.69 m | ~0.26 m |
| **UHF Tactical** | 462.5625 MHz | 0.65 m | ~0.24 m |

> **เคล็ดลับ:** เมื่อสั่งเปลี่ยนความถี่ผ่านปุ่ม **Sync 3 Stations** หรือเปิด **Auto Frequency Scanner** บน Web Dashboard ระบบจะคำนวณและส่งค่า `ant_spacing_meters` ไปอัปเดต `_share/settings.json` ของ `krakensdr_doa` ทั้ง 3 สถานีให้อัตโนมัติ

---

## ระบบ Auto Frequency Scanner / Hopping List (สแกนวน 3 สถานีพร้อมกัน)

ควบคุมได้จากแท็บ **Scanner** บน Web Dashboard หรือกำหนดล่วงหน้าใน `config/server.example.yaml` (`scanner:`):
- **Synchronized Hopping:** เซิร์ฟเวอร์กลางสั่งจูนความถี่ + `ant_spacing_meters` ให้สถานีทั้ง 3 จุดกระโดดไปยังช่อง VHF/UHF เดียวกันพร้อมกันตามลำดับ
- **Retune Settle Window (`settle_sec`):** หน่วงเวลาสั้นๆ หลังสลับความถี่เพื่อให้ KrakenSDR รีจูนและปรับเฟสเรียบร้อยก่อนเริ่มจับสัญญาณ
- **Hold-on-Signal (`hold_on_signal`):** เมื่อพบสัญญาณบนช่องที่กำลังสแกน ระบบจะหยุดค้าง (`HOLDING`) ตามเวลา `hold_sec` (สูงสุดไม่เกิน `max_hold_sec`) เพื่อให้ทั้ง 3 สถานีตัดพิกัดและส่งเป้าหมายเข้า ATAK ให้แม่นยำก่อนเลื่อนไปช่องถัดไป
- **Lock UCA Spacing (`lock_ant_spacing_m`):** กรณีติดตั้งสายอากาศชุดเดียวแบบประนีประนอม (เช่น `0.30 m`) สามารถล็อกค่านี้ไว้ขณะสแกนข้ามย่าน VHF+UHF ได้
- **Multi-Emitter Scan Simulator:** เปิดโหมด *Multi-Emitter Scan Test* ในแท็บ Simulator แล้วกด **Auto Scan** เพื่อทดสอบการสแกนพบเป้าหมายทั้งย่าน VHF (`145.000 MHz`) และ UHF (`433.920 MHz`) ข้ามช่องได้ทันที

---

## การเชื่อมต่อเข้า ATAK

รองรับ 3 ช่องทางพร้อมกัน (ตั้งค่าได้ใน `config/server.example.yaml` หรือปรับแบบเรียลไทม์บนแท็บ **ATAK CoT**):

1. **UDP Multicast (`239.2.3.1:6969`)**: สำหรับวง LAN/WiFi/VPN เดียวกัน เครื่อง ATAK จะเห็นสถานี เส้น LOB เป้าหมาย และวงรี 95% ทันทีโดยไม่ต้องมี TAK Server
2. **UDP Unicast (`<ATAK_IP>:4242`)**: ส่งตรงไปยังเครื่อง ATAK ผ่าน VPN (WireGuard/Tailscale) กรณีเครือข่ายไม่รองรับ Multicast
3. **TAK Server (TCP / mTLS — รองรับ Official TAK Server, OpenTAKServer และ FreeTAKServer):**
   - **วิธีง่ายที่สุด (Auto Data Package):** อัปโหลดไฟล์ **ATAK Data Package (`.zip`)** หรือไฟล์ใบรับรอง **`.p12`/`.pfx`** ผ่านแท็บ **ATAK CoT** บน Web Dashboard ได้เลย ระบบจะอ่าน `.pref` แตกใบรับรอง `ca.pem`, `client.pem`, `client.key` ลงในโฟลเดอร์ `certs/tak/` (ไม่อยู่ใน git) และเชื่อมต่อ mTLS ให้อัตโนมัติ (รองรับไฟล์ `.p12` รุ่นเก่าด้วย `openssl -legacy` fallback)
   - หรือกำหนด `tak_server_data_package: "certs/takserver-datapackage.zip"` ใน `server.yaml` เพื่อให้โหลดและเชื่อมต่อ mTLS อัตโนมัติทุกครั้งที่เปิดเซิร์ฟเวอร์

### การตั้งค่าพื้นที่ปฏิบัติงาน (Operating Area) & ย่านความถี่จริง
- ชุด Preset เริ่มต้นครอบคลุมย่าน **VHF High (136–174 MHz)** และ **UHF Commercial / PMR / ISM (400–470 MHz)**
- สามารถเปลี่ยนพิกัดเริ่มต้นแผนที่และพื้นที่ปฏิบัติงานได้ทันทีในแท็บ **Area** (เลือกจังหวัด Preset หรือกด *Use Current Map Center* แล้วบันทึก) ระบบจะบันทึกค่าไว้ใน `data/area_config.json` ถาวรข้ามการรีสตาร์ทเซิร์ฟเวอร์

### รายการ CoT ที่ส่งเข้า ATAK
- **สถานี DF ทั้ง 3 จุด** (`a-f-G-E-S`): แสดงตำแหน่ง ทิศทางเสา ความถี่ และค่ากำลังสัญญาณล่าสุด
- **เส้นมุมทิศ LOB** (`u-d-f`): ลากเส้นจากแต่ละสถานีตามมุมทิศจริง (สีเปลี่ยนตาม Confidence)
- **เป้าหมายที่ตัดพิกัดได้** (`a-u-G-E-S` หรือ `a-h-G-E-S`): แสดงพิกัด พร้อมค่า `ce` (Circular Error) และรายละเอียดความถี่/GDOP ใน Remarks
- **วงรีความคลาดเคลื่อน 95%** (`u-d-f` Polygon): แสดงขอบเขตพื้นที่น่าจะเป็นของแหล่งกำเนิดคลื่น (หายไปอัตโนมัติเมื่อพ้นเวลา Stale)

---

## การซิงค์เวลา 3 สถานีด้วย GPS + Chrony (รองรับงานออฟไลน์)

เนื่องจาก Raspberry Pi (รุ่น Pi 4) ไม่มีถ่าน RTC หากเปิดเครื่องหน้างานที่ไม่มีอินเทอร์เน็ต นาฬิกาอาจเพี้ยนจนจับคู่เส้นมุมทิศจาก 3 สถานีไม่ได้ ระบบจึงออกแบบการซิงค์เวลาไว้ 3 ชั้น:

1. **ฝั่ง Raspberry Pi ทั้ง 3 สถานี (GPS + `chrony`):**
   ```bash
   # กรณีใช้ USB GPS (เช่น u-blox VK-162 / BU-353N -> แม่น ~10-50 ms ออฟไลน์)
   sudo bash deploy/setup_gps_timesync.sh --mode usb --device /dev/ttyACM0 --server-ip <CENTRAL_SERVER_IP>

   # กรณีใช้ UART GPS + ขา 1PPS ต่อ GPIO 18 (เช่น u-blox NEO-M8N/M9N -> Stratum-1 <10 us)
   sudo bash deploy/setup_gps_timesync.sh --mode pps --device /dev/ttyAMA0 --pps-gpio 18 --server-ip <CENTRAL_SERVER_IP>

   # ตรวจสอบสถานะการซิงค์เวลา
   bash deploy/setup_gps_timesync.sh --verify
   ```
2. **ฝั่งเซิร์ฟเวอร์กลาง (Local NTP Fallback):** คัดลอก `deploy/chrony-server.conf` ไปที่ `/etc/chrony/conf.d/kraken-server-ntp.conf` แล้วรัน `sudo systemctl restart chrony` เพื่อให้สถานีที่อยู่ในจุดอับ GPS ยังซิงค์เวลาตรงกับเซิร์ฟเวอร์กลางผ่าน LAN/VPN ได้
3. **ในซอฟต์แวร์ (Clock-Sync Monitor & Auto-Compensation):** Edge Agent วัดค่า `clock_offset_ms` ผ่าน WebSocket และอ่านสถานะ `GPS+PPS / GPS / NTP` มาแสดงบน Web Dashboard หากสถานีใดเวลาเพี้ยนเกิน 1 วินาที ระบบจะชดเชยเวลาให้อัตโนมัติ (`AUTO-COMP`) เพื่อให้ตัดพิกัด 3 สถานีได้ต่อเนื่องไม่หลุดกลางงาน

---

## ฟีเจอร์ภาคสนาม v0.2.0 (Tactical Field Suite)

1. **2D Kalman Filter (ประมาณความเร็ว & ทิศทางเป้าหมายเคลื่อนที่):** ฟิวชันตำแหน่งพร้อมความเร็ว (`speed_mps`, `course_deg`) แสดงลูกศรทิศทางบนแผนที่ และส่ง `<track course="..." speed="..."/>` เข้า ATAK อัตโนมัติ
2. **1-Click Field Calibration Wizard (แท็บ `Setup`):** ตั้งเครื่องส่งอ้างอิงที่รู้พิกัด (หรือคลิกจุดบนแผนที่) → กด *Preview* ดูมุมเพี้ยนของทั้ง 3 สถานี → กด *Apply & Save* เพื่อส่งค่า `cal_offset_deg` ผ่าน WebSocket และบันทึกลง `station.yaml` ของ Raspberry Pi อัตโนมัติ
3. **2D Likelihood Heatmap Overlay:** กดปุ่ม **Heatmap** บนแถบเครื่องมือเพื่อดูพื้นที่ความน่าจะเป็นของแหล่งกำเนิดคลื่นแบบ 2 มิติ (ช่วยวิเคราะห์สัญญาณสะท้อน Multipath ในเมืองได้ชัดเจน)
4. **Watchlist + Geofence + Alerts (แท็บ `Alerts`):** ตั้งความถี่เฝ้าระวังและวาดกรอบเขตหวงห้าม (Polygon) บนแผนที่ เมื่อพบเป้าหมายระบบจะยกระดับหมุด ATAK เป็น **Hostile (`a-h-G-E-S`)** อัตโนมัติ พร้อมเสียงเตือนบนหน้าจอ และส่งแจ้งเตือนเข้า **Telegram Bot / Webhook** (มีระบบ Cooldown กันแจ้งเตือนซ้ำ)
5. **Mission Recorder, Replay & KML/KMZ Export (แท็บ `Mission`):** กด **REC** บันทึกภารกิจทั้งหมดลงดิสก์ ย้อนดูบนแผนที่ด้วย Timeline Scrubber (`1x / 2x / 5x`) และกด **KMZ / KML** ส่งออกไปเปิดใน Google Earth หรือ ATAK ได้ทันที
6. **พิกัด MGRS + สถานะเครื่อง Raspberry Pi + แผนที่ออฟไลน์ (MBTiles):**
   - แปลงพิกัด **MGRS (Military Grid Reference System)** อัตโนมัติบนทุกสถานี/เป้าหมาย พร้อมปุ่ม Copy 1 คลิก และส่งแนบใน Remarks ของ ATAK
   - ตรวจวัด **อุณหภูมิ CPU (°C), โหลด CPU (%), RAM (%) และ Uptime** ของ Raspberry Pi ทั้ง 3 เครื่องแบบเรียลไทม์ (แจ้งเตือนสีแดงหาก CPU > 75°C)
   - รองรับแผนที่ออฟไลน์ 100% ผ่าน `/tiles/{z}/{x}/{y}.png`: อัปโหลดไฟล์ **`.mbtiles`** ในแท็บ `Setup` หรือแคชอัตโนมัติลง `data/tiles/` พร้อมกริดพิกัดสีเข้ม (Tactical Offline Grid) เมื่อไม่มีอินเทอร์เน็ต
7. **1-Kraken Mobile / Multi-Point DF Mode (มีเครื่องเดียวก็ตัดพิกัดได้!):** ติ๊กเปิด **Enable 1-Kraken Mode** ในแท็บ `Ops` แล้วขับรถหรือย้ายจุดตั้งเสาห่างกัน ≥ 80 เมตร ระบบจะเก็บจุดอ้างอิง (`P1, P2, P3...`) มาตัดพิกัดสร้างวงรี 95%, Heatmap และส่งเข้า ATAK อัตโนมัติ (มีปุ่ม **Pin Point**, **Clear Pts** และ **Test 1-Kraken Sim** ในตัว)
8. **Site Deployment Planner + Terrain/SRTM Mountain Check (แท็บ `Plan` — ออกแบบการติดตั้งก่อนออกพื้นที่จริง):** คลิกวาง/ลากหมุด 2–4 สถานีบนแผนที่จริง ดูโซนความแม่นยำ 2 มิติ (**CEP / GDOP**), วงระยะสายตาวิทยุ (**RLOS**) ตามความสูงเสา, คำนวณขนาดโครงเสา **UCA 5 ต้น**, คลิก **Probe Target** เพื่อดู **กราฟหน้าตัดภูมิประเทศ (Terrain Elevation Profile + 1st Fresnel Zone + Knife-Edge Diffraction)** เช็คภูเขาบังคลื่น (รองรับทั้งออนไลน์และอัปโหลดไฟล์ **SRTM `.hgt`** ออฟไลน์) พร้อมกดส่งออกชุดไฟล์ **`station.yaml` (.zip)** + **แผนจุดตั้งเสา (.kmz)** ไปเปิดนำทางใน ATAK ได้ทันที

---

## รันชุดทดสอบ (Tests)

```bash
pytest -v
```
