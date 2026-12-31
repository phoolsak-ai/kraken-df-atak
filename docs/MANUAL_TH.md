# คู่มือการติดตั้งและใช้งานภาคสนาม
## ระบบดักรับและหาพิกัดคลื่นวิทยุ VHF/UHF แบบกระจาย 3 สถานีด้วย KrakenSDR พร้อมเชื่อมต่อ ATAK

**Repository:** `https://github.com/phoolsak-ai/kraken-df-atak`

---

## สารบัญ
1. [ภาพรวมระบบและสถาปัตยกรรม](#1-ภาพรวมระบบและสถาปัตยกรรม)
2. [ฮาร์ดแวร์ การจัดวาง 3 สถานี และสายอากาศ VHF/UHF](#2-ฮาร์ดแวร์-การจัดวาง-3-สถานี-และสายอากาศ-vhfuhf)
3. [การเชื่อมต่อเครือข่ายและพอร์ตที่ใช้งาน](#3-การเชื่อมต่อเครือข่ายและพอร์ตที่ใช้งาน)
4. [การติดตั้งฝั่งเซิร์ฟเวอร์กลาง (Central Server)](#4-การติดตั้งฝั่งเซิร์ฟเวอร์กลาง-central-server)
5. [การติดตั้งฝั่งสถานี KrakenSDR ทั้ง 3 จุด (Raspberry Pi)](#5-การติดตั้งฝั่งสถานี-krakensdr-ทั้ง-3-จุด-raspberry-pi)
6. [การซิงค์เวลาด้วย GPS + Chrony (รองรับงานออฟไลน์)](#6-การซิงค์เวลาด้วย-gps--chrony-รองรับงานออฟไลน์)
7. [การคาริเบรตมุมทิศเสาอากาศก่อนออกงานจริง](#7-การคาริเบรตมุมทิศเสาอากาศก่อนออกงานจริง)
8. [การเชื่อมต่อเข้า ATAK / WinTAK / TAK Server](#8-การเชื่อมต่อเข้า-atak--wintak--tak-server)
9. [คู่มือการใช้งาน Web Dashboard และ Auto Frequency Scanner](#9-คู่มือการใช้งาน-web-dashboard-และ-auto-frequency-scanner)
10. [การทดสอบระบบก่อนออกภาคสนามด้วย 3-Station Simulator](#10-การทดสอบระบบก่อนออกภาคสนามด้วย-3-station-simulator)
11. [การแก้ไขปัญหาที่พบบ่อยภาคสนาม (Troubleshooting)](#11-การแก้ไขปัญหาที่พบบ่อยภาคสนาม-troubleshooting)
12. [รายการอุปกรณ์และงบประมาณประมาณการ (Bill of Materials)](#12-รายการอุปกรณ์และงบประมาณประมาณการ-bill-of-materials)
13. [ฟีเจอร์ภาคสนามขั้นสูง v0.2.0 (Tactical Field Suite)](#13-ฟีเจอร์ภาคสนามขั้นสูง-v020-tactical-field-suite)

---

## 1. ภาพรวมระบบและสถาปัตยกรรม

ระบบประกอบด้วย 3 ส่วนหลักที่ทำงานร่วมกันแบบเรียลไทม์:

```
┌───────────────────────────┐  ┌───────────────────────────┐  ┌───────────────────────────┐
│ สถานีที่ 1 (DF-ALPHA)     │  │ สถานีที่ 2 (DF-BRAVO)     │  │ สถานีที่ 3 (DF-CHARLIE)   │
│ KrakenSDR + 5x UCA Antenna│  │ KrakenSDR + 5x UCA Antenna│  │ KrakenSDR + 5x UCA Antenna│
│ Raspberry Pi + GPS/Chrony │  │ Raspberry Pi + GPS/Chrony │  │ Raspberry Pi + GPS/Chrony │
│ krakensdr_doa + Edge Agent│  │ krakensdr_doa + Edge Agent│  │ krakensdr_doa + Edge Agent│
└─────────────┬─────────────┘  └─────────────┬─────────────┘  └─────────────┬─────────────┘
              │      LAN / 4G-5G / Tailscale / WireGuard (WebSocket)        │
              └──────────────────────────────┼──────────────────────────────┘
                                             ▼
                  ┌─────────────────────────────────────────────────────┐
                  │         Central Fusion Server (FastAPI)             │
                  │ • รับค่า DoA + พิกัด + เวลา จากทั้ง 3 สถานี          │
                  │ • ตัดพิกัดด้วย Stansfield WLS + Angular MLE (WGS84)  │
                  │ • ตัดสัญญาณสะท้อน (Multipath Outlier Rejection)     │
                  │ • คำนวณ 95% Error Ellipse / CEP / GDOP              │
                  │ • สั่งจูนความถี่ & Auto Frequency Scanner พร้อมกัน    │
                  │ • Web Dashboard + SQLite + Export GeoJSON           │
                  └──────────────────────────┬──────────────────────────┘
                                             │ Cursor on Target (CoT 2.0 XML)
                   ┌─────────────────────────┼─────────────────────────┐
                   ▼                         ▼                         ▼
         UDP Multicast (LAN)       UDP Unicast (VPN/Direct)    TAK Server (TCP / mTLS)
         239.2.3.1:6969            ATAK EUD IP:4242            Official / OpenTAK / FreeTAK
```

---

## 2. ฮาร์ดแวร์ การจัดวาง 3 สถานี และสายอากาศ VHF/UHF

### 2.1 รายการฮาร์ดแวร์ต่อ 1 สถานี (เตรียมทั้งหมด 3 ชุด)
| รายการ | ข้อแนะนำ |
| :--- | :--- |
| **KrakenSDR** | 1 ตัว/สถานี (พร้อมสายอากาศ 5 ต้น + สาย Coax ความยาวเท่ากันทุกเส้น) |
| **Single-Board Computer** | Raspberry Pi 4 (4GB+) หรือ Pi 5 / Orange Pi 5 / Mini PC |
| **ภาคจ่ายไฟ (สำคัญมาก)** | ใช้ Power Supply **5V 3A+ แยกกัน** ระหว่าง KrakenSDR กับ Raspberry Pi (ห้ามดึงไฟเลี้ยง KrakenSDR จากพอร์ต USB ของ Pi โดยตรง) |
| **โมดูล GPS** | แบบง่าย: USB GPS (u-blox VK-162 / BU-353N)<br>แบบแม่นยำสูง: UART u-blox NEO-M8N / M9N พร้อมขา **1PPS** |
| **การเชื่อมต่อเครือข่าย** | 4G/5G Router/Pocket WiFi + WireGuard หรือ Tailscale VPN |

### 2.2 การวางระยะห่างสายอากาศวงกลม 5 ต้น (UCA Spacing)
KrakenSDR ใช้หลักการ Phase-Coherent 5 ช่องสัญญาณ ระยะห่างระหว่างเสาที่ติดกัน (Inter-element Spacing) ควรอยู่ที่ประมาณ **`0.30λ – 0.45λ`** และ**ห้ามเกิน `0.50λ`** เพื่อป้องกันปัญหา Spatial Aliasing (มุมทิศเพี้ยนหลายยอด):

| ย่านความถี่ | ความถี่ตัวอย่าง | ความยาวคลื่น (λ) | ระยะห่างเสา UCA แนะนำ (~0.38λ) | เส้นผ่านศูนย์กลางวงเสา (โดยประมาณ) |
| :--- | :---: | :---: | :---: | :---: |
| **VHF High (ต่ำ)** | 138.000 MHz | 2.17 m | **0.82 m** | ~1.40 m |
| **VHF 2m** | 145.000 MHz | 2.07 m | **0.78 m** | ~1.33 m |
| **VHF Land Mobile** | 152.000 MHz | 1.97 m | **0.75 m** | ~1.28 m |
| **VHF Gov / Dispatch** | 155.500 MHz | 1.93 m | **0.73 m** | ~1.24 m |
| **VHF Public Safety** | 162.500 MHz | 1.85 m | **0.70 m** | ~1.19 m |
| **VHF Rescue** | 168.275 MHz | 1.78 m | **0.68 m** | ~1.16 m |
| **UHF Commercial 422** | 422.200 MHz | 0.71 m | **0.27 m** | ~0.46 m |
| **UHF ISM 433** | 433.920 MHz | 0.69 m | **0.26 m** | ~0.44 m |
| **UHF PMR446** | 446.006 MHz | 0.67 m | **0.25 m** | ~0.43 m |
| **UHF Tactical 462** | 462.5625 MHz | 0.65 m | **0.24 m** | ~0.41 m |

> **ข้อแนะนำหน้างานสำหรับการใช้ทั้ง VHF และ UHF:**
> - **วิธีแม่นยำสูงสุด:** มีชุดเสา 2 ชุด (ชุด VHF ~0.72 m และชุด UHF ~0.25 m) หรือสลับผ่าน RF Switch
> - **วิธีใช้เสาชุดเดียวสแกนข้ามย่าน:** ตั้งระยะเสาไว้ที่ประมาณ **0.25–0.30 m** (เพื่อไม่ให้เกิด Aliasing ที่ UHF 460 MHz ส่วนย่าน VHF จะยังหาทิศได้แม้ความคมของยอดมุมจะกว้างขึ้นเล็กน้อย) แล้วตั้งค่า **`Lock UCA Spacing`** ในแท็บ Scanner ให้ตรงกับระยะเสาจริงที่ติดตั้ง (เช่น `0.28`)

### 2.3 หลักการจัดวางรูปทรงของทั้ง 3 สถานี (Geometry / GDOP)
- วาง 3 สถานีเป็น **รูปสามเหลี่ยมล้อมพื้นที่เป้าหมาย** (มุมที่เส้นมุมทิศตัดกันดีที่สุดคือ `60° – 120°`, ค่า GDOP ใกล้ `1.0 – 2.5`)
- **หลีกเลี่ยงการวาง 3 สถานีเรียงเป็นเส้นตรงเดียวกัน** เพราะจะทำให้เส้นมุมทิศขนานกัน (GDOP สูง, วงรีความคลาดเคลื่อนจะยืดยาวมาก)
- ระยะห่างระหว่างสถานี (Baseline) แนะนำ **2–15 กม.** สำหรับพื้นที่เมือง/ชานเมือง หรือ **10–40 กม.** สำหรับพื้นที่เปิดโล่ง/ภูเขา
- วางเสาอากาศให้พ้นสิ่งกีดขวางโลหะและตึกสูงอย่างน้อย 1–2 เมตร เพื่อลดสัญญาณสะท้อน (Multipath)

---

## 3. การเชื่อมต่อเครือข่ายและพอร์ตที่ใช้งาน

แนะนำให้เชื่อมทั้ง **Central Server**, **Raspberry Pi ทั้ง 3 เครื่อง** และ **เครื่อง ATAK** ให้อยู่ในวง VPN เดียวกัน (เช่น **Tailscale** หรือ **WireGuard**) เพื่อความปลอดภัยและไม่ต้องตั้ง Port Forwarding บน 4G/5G:

| พอร์ต / โปรโตคอล | ต้นทาง → ปลายทาง | หน้าที่ |
| :--- | :--- | :--- |
| `8080/tcp` | Edge Agent / Browser → Central Server | WebSocket รับค่า Bearing, สั่งจูนความถี่, Web Dashboard |
| `8081/tcp` | Edge Agent → `localhost` (บน Pi) | อ่านค่า `DOA_value.html` จาก `krakensdr_doa` |
| `2947/tcp` | Edge Agent → `localhost` (บน Pi) | อ่านพิกัดและ Heading จาก `gpsd` (โหมด Mobile) |
| `123/udp` | Raspberry Pi → Central Server | Local NTP สำรอง (`chrony`) กรณีไม่มีอินเทอร์เน็ต |
| `6969/udp` | Central Server → `239.2.3.1` | ATAK CoT UDP Multicast (วง LAN/WiFi) |
| `4242/udp` | Central Server → เครื่อง ATAK | ATAK CoT UDP Unicast (ผ่าน VPN) |
| `8089/tcp` | Central Server → TAK Server | ATAK CoT ผ่าน mTLS (TLS 1.2/1.3) |

---

## 4. การติดตั้งฝั่งเซิร์ฟเวอร์กลาง (Central Server)

รองรับ Ubuntu / Debian / Raspberry Pi OS (64-bit) ที่ติดตั้ง Python 3.10 ขึ้นไป:

```bash
# 1. ดาวน์โหลดโปรเจค
git clone https://github.com/phoolsak-ai/kraken-df-atak.git
cd kraken-df-atak

# 2. สร้าง Virtual Environment และติดตั้งไลบรารี
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. สร้างไฟล์ตั้งค่าจากตัวอย่าง
cp config/server.example.yaml server.yaml
nano server.yaml
```

### รันทดสอบแบบ Manual
```bash
KRAKEN_DF_CONFIG=server.yaml uvicorn kraken_df.server.app:app --host 0.0.0.0 --port 8080
```
จากนั้นเปิดเบราว์เซอร์ไปที่ `http://<SERVER_IP>:8080`

### ตั้งให้รันอัตโนมัติเมื่อเปิดเครื่อง (`systemd`)
```bash
sudo mkdir -p /opt/kraken-df-atak /etc/kraken-df
sudo cp -r . /opt/kraken-df-atak/
sudo cp server.yaml /etc/kraken-df/server.yaml
sudo cp deploy/kraken-server.service /etc/systemd/system/
# แก้ User ใน /etc/systemd/system/kraken-server.service ให้ตรงกับ user ของเครื่อง
sudo systemctl daemon-reload
sudo systemctl enable --now kraken-server
sudo journalctl -u kraken-server -f
```

### ตั้งเซิร์ฟเวอร์กลางเป็น Local NTP สำรอง (แนะนำ)
```bash
sudo apt-get install -y chrony
sudo cp deploy/chrony-server.conf /etc/chrony/conf.d/kraken-server-ntp.conf
sudo systemctl restart chrony
```

---

## 5. การติดตั้งฝั่งสถานี KrakenSDR ทั้ง 3 จุด (Raspberry Pi)

ทำขั้นตอนต่อไปนี้บน Raspberry Pi ทั้ง 3 เครื่อง (สมมติตั้งชื่อเป็น `kraken-1` / `DF-ALPHA`, `kraken-2` / `DF-BRAVO`, `kraken-3` / `DF-CHARLIE`):

### 5.1 ตรวจสอบ `krakensdr_doa`
- ตรวจสอบว่า `heimdall_daq_fw` และ `krakensdr_doa` ทำงานปกติและเข้าดูค่า DoA ได้ที่:
  ```bash
  curl http://127.0.0.1:8081/DOA_value.html
  ```
  ควรเห็นข้อมูล CSV เช่น `1735550000000, 127.5, 9.42, -28.3, 145000000, UCA, ...`

### 5.2 ติดตั้ง Edge Agent
```bash
git clone https://github.com/phoolsak-ai/kraken-df-atak.git
cd kraken-df-atak
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-edge.txt

cp config/station.example.yaml station.yaml
nano station.yaml
```

### 5.3 ตัวอย่างการตั้งค่า `station.yaml`

**สถานีประจำที่ (Fixed Station):**
```yaml
station_id: "kraken-1"
callsign: "DF-ALPHA"
mode: "fixed"
fixed_lat: 13.8150
fixed_lon: 100.4600
fixed_alt_m: 25.0
fixed_heading_deg: 0.0          # หันเสาต้นที่ 0 ไปทางทิศเหนือจริง (True North)
cal_offset_deg: 0.0             # ค่าชดเชยที่ได้จากการคาริเบรตหน้างาน
magnetic_declination_deg: -0.5

kraken_doa_url: "http://127.0.0.1:8081/DOA_value.html"
kraken_settings_path: "/home/krakenrf/krakensdr_doa/krakensdr_doa/_share/settings.json"

server_ws_url: "ws://100.64.0.1:8080/ws/station/kraken-1"
server_http_url: "http://100.64.0.1:8080/api/v1/bearings"
```

**สถานีติดรถเคลื่อนที่ (Mobile Station):**
```yaml
station_id: "kraken-3"
callsign: "DF-CHARLIE-MOB"
mode: "mobile"
gps_source: "gpsd"              # หรือ "kraken" หากใช้ GPS ของ krakensdr_doa
gpsd_host: "127.0.0.1"
gpsd_port: 2947
cal_offset_deg: 0.0             # หันเสาต้นที่ 0 ไปทางหน้ารถ (0° = หน้ารถ)
```

### 5.4 รัน Edge Agent (และตั้งเป็น Service อัตโนมัติ)
```bash
# รันทดสอบ
python -m kraken_df.edge.agent --config station.yaml

# ติดตั้งเป็น systemd service ให้รันอัตโนมัติทุกครั้งที่เปิด Pi
sudo mkdir -p /opt/kraken-df-atak /etc/kraken-df
sudo cp -r . /opt/kraken-df-atak/
sudo cp station.yaml /etc/kraken-df/station.yaml
sudo cp deploy/kraken-edge.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kraken-edge
sudo journalctl -u kraken-edge -f
```

---

## 6. การซิงค์เวลาด้วย GPS + Chrony (รองรับงานออฟไลน์)

เนื่องจาก Raspberry Pi 4 ไม่มีแบตเตอรี่ RTC หากบูตเครื่องภาคสนามที่ไม่มีอินเทอร์เน็ต นาฬิกาเครื่องจะเพี้ยนมาก ระบบจึงเตรียมสคริปต์อัตโนมัติไว้ให้ 2 รูปแบบ:

### วิธีที่ A: ใช้ USB GPS (ง่ายที่สุด แนะนำสำหรับเริ่มต้น — แม่น ~10–50 ms)
เสียบ USB GPS (เช่น u-blox VK-162 / BU-353N) แล้วรันบน Raspberry Pi ทั้ง 3 เครื่อง:
```bash
sudo bash deploy/setup_gps_timesync.sh \
  --mode usb \
  --device /dev/ttyACM0 \
  --server-ip <IP_ของเซิร์ฟเวอร์กลาง>
```

### วิธีที่ B: ใช้ UART GPS + 1PPS (ความแม่นระดับ Stratum-1 < 10 µs)
ต่อสายโมดูล u-blox NEO-M8N / M9N เข้ากับขา GPIO ของ Raspberry Pi:
| ขาโมดูล GPS | ขา Raspberry Pi (40-pin Header) |
| :--- | :--- |
| `VCC` | Pin 1 (`3.3V`) หรือ Pin 2 (`5V` ตามสเปกบอร์ด) |
| `GND` | Pin 6 (`GND`) |
| `TXD` | Pin 10 (`GPIO 15 / RXD`) |
| `RXD` | Pin 8 (`GPIO 14 / TXD`) |
| `PPS` | Pin 12 (**`GPIO 18`**) |

จากนั้นรันสคริปต์แล้วรีบูต 1 ครั้ง:
```bash
sudo bash deploy/setup_gps_timesync.sh \
  --mode pps \
  --device /dev/ttyAMA0 \
  --pps-gpio 18 \
  --server-ip <IP_ของเซิร์ฟเวอร์กลาง>

sudo reboot
```

### ตรวจสอบสถานะการซิงค์เวลา
```bash
bash deploy/setup_gps_timesync.sh --verify
```
หากสำเร็จจะเห็นสัญลักษณ์ `#* PPS` หรือ `#* GPS` ในตาราง `chronyc sources` และบน Web Dashboard จะขึ้นสีเขียว **`SYNC: 3/3 LOCKED`** (กรณีสถานีใดนาฬิกาหลุดเกิน 1 วินาที ระบบจะชดเชยให้อัตโนมัติพร้อมขึ้นเตือนสีแดง `COMP`)

---

## 7. การคาริเบรตมุมทิศเสาอากาศก่อนออกงานจริง

เพื่อให้ทั้ง 3 สถานีตัดพิกัดได้แม่นยำระดับไม่กี่สิบเมตร ควรคาริเบรตมุมทิศ (`cal_offset_deg`) ของแต่ละสถานีทุกครั้งที่ตั้งเสาใหม่:

1. นำวิทยุสื่อสารมือถือ (ความถี่ทดสอบ เช่น `145.000 MHz` หรือ `433.920 MHz`) ไปยืนในจุดที่มองเห็นเสาสถานีชัดเจน ห่างออกไปประมาณ **100–300 เมตร**
2. จดพิกัด GPS ของจุดทดสอบ แล้วหามุมทิศจริงจากสถานีไปยังจุดทดสอบ (True Azimuth เช่น `120.0°`)
3. กดคีย์ส่งสัญญาณ แล้วดูค่า `LOB` ของสถานีนั้นบน Web Dashboard (สมมติอ่านได้ `126.5°`)
4. คำนวณค่าชดเชย:
   $$\text{cal\_offset\_deg} = \text{มุมจริง} - \text{มุมที่อ่านได้} = 120.0 - 126.5 = -6.5^\circ$$
5. นำ `-6.5` ไปใส่ใน `cal_offset_deg` ของไฟล์ `station.yaml` แล้วรีสตาร์ท Edge Agent
6. **ตรวจสอบทิศทางการหมุน (`invert_doa`):** เดินย้ายตำแหน่งไปทาง **ตามเข็มนาฬิกา** มุมที่อ่านได้ต้อง**เพิ่มขึ้น** หากมุมลดลงให้ตั้ง `invert_doa: true` ใน `station.yaml`

---

## 8. การเชื่อมต่อเข้า ATAK / WinTAK / TAK Server

สามารถเปิดใช้งานได้พร้อมกันทั้ง 3 ช่องทางผ่าน **Web Dashboard → แท็บ `ATAK CoT`** หรือไฟล์ `server.yaml`:

### 8.1 วิธีที่ 1: UDP Multicast (วง LAN / WiFi เดียวกัน — ไม่ต้องมี TAK Server)
- เปิดติ๊ก **UDP Multicast** ใช้ค่าเริ่มต้น `239.2.3.1:6969`
- เปิดแอป ATAK บนมือถือ/แท็บเล็ตในวง WiFi เดียวกัน → เป้าหมาย เส้น LOB และสถานีจะขึ้นบนแผนที่ ATAK ทันที

### 8.2 วิธีที่ 2: UDP Unicast (ส่งตรงผ่าน VPN / Tailscale / WireGuard)
- เปิดติ๊ก **UDP Unicast** แล้วกรอก IP ของเครื่อง ATAK เช่น `100.64.0.25:4242` (ใส่หลายเครื่องได้ คั่นด้วยเครื่องหมาย `,`)
- บนแอป ATAK: เข้า `Settings → Network Preferences → Manage Inputs` ตรวจสอบว่ามี UDP Input พอร์ต `4242` เปิดอยู่

### 8.3 วิธีที่ 3: TAK Server แบบ mTLS (Official TAK Server / OpenTAKServer / FreeTAKServer)
- **วิธีนำเข้าอัตโนมัติผ่านหน้าเว็บ (แนะนำ):**
  1. ดาวน์โหลดไฟล์ **Data Package (`.zip`)** หรือไฟล์ใบรับรอง **`.p12`** จาก TAK Server
  2. เปิด **Web Dashboard → แท็บ `ATAK CoT` → กล่อง `TAK Server Data Package (.zip / .p12)`**
  3. เลือกไฟล์ `.zip` (หรือเลือก Client `.p12` + CA `.p12/.pem` แยกกัน) ใส่รหัสผ่าน (หรือปล่อยว่างให้ระบบอ่านจาก `.pref` / ค่าเริ่มต้น `atakatak`)
  4. กด **Import & Connect mTLS** → ระบบจะแตกไฟล์ใบรับรองลงใน `certs/tak/` ตั้งค่า `host:port` และเชื่อมต่อ mTLS ให้อัตโนมัติ พร้อมแสดงชื่อ `CN` และวันหมดอายุ
- **วิธีโหลดอัตโนมัติตอนเปิดเครื่อง:** วางไฟล์ `.zip` ไว้ที่ `certs/takserver.zip` แล้วระบุ `tak_server_data_package: "certs/takserver.zip"` ใน `server.yaml`

### 8.4 สัญลักษณ์ที่แสดงผลบนหน้าจอ ATAK
| วัตถุบน ATAK | CoT Type | คำอธิบาย |
| :--- | :---: | :--- |
| **สถานี DF ทั้ง 3 จุด** | `a-f-G-E-S` | หมุดฝ่ายเดียวกัน แสดงความถี่, มุมล่าสุด, สถานะ `GPS` และ `TimeSync` ใน Remarks |
| **เส้นมุมทิศ (LOB)** | `u-d-f` | เส้นลากจากสถานี (สีฟ้า = Confidence สูง, สีเหลือง = ปานกลาง, เส้นประแดง = ถูกตัดเป็น Multipath) |
| **เป้าหมายที่ตัดพิกัดได้** | `a-u-G-E-S` / `a-h-G-E-S` | หมุดเป้าหมายพร้อมวง `ce` (95% CEP), ความถี่ MHz, ย่าน VHF/UHF, GDOP และค่ากำลังสัญญาณ |
| **วงรีความคลาดเคลื่อน 95%** | `u-d-f` (Polygon) | พื้นที่สีส้มโปร่งแสดงความน่าจะเป็น 95% (หายไปอัตโนมัติเมื่อพ้นเวลา Stale) |

---

## 9. คู่มือการใช้งาน Web Dashboard และ Auto Frequency Scanner

เข้าใช้งานได้ที่ `http://<SERVER_IP>:8080` แบ่งเป็น 5 แท็บหลัก:

1. **แถบจูนความถี่ด้านบน (RF Sync Bar):**
   - เลือกช่องความถี่จาก Preset (VHF High `136–174 MHz` / UHF `400–470 MHz`) หรือพิมพ์ความถี่เอง แล้วกด **Sync 3 Stations** เพื่อสั่งทั้ง 3 สถานีเปลี่ยนความถี่และ `ant_spacing_meters` พร้อมกัน
   - กด **GeoJSON** เพื่อดาวน์โหลดประวัติพิกัดเป้าหมายทั้งหมดไปเปิดใน QGIS / Google Earth
2. **แท็บ `Live Ops`:**
   - ดูรายการเป้าหมายที่ตรวจพบ (พิกัด, 95% CEP, GDOP, RMS Residual, จำนวนสถานีที่ใช้)
   - ดูสถานะสถานีทั้ง 3 จุด (Online/Offline, Fixed/Mobile, มุม LOB, Confidence, Power dB, สถานะ `TIME` และ `GPS`)
3. **แท็บ `Scanner` (Auto Frequency Scanner / Hopping List):**
   - กด **Start Scan** (หรือปุ่ม **Auto Scan** ด้านบน) เพื่อให้ทั้ง 3 สถานีสแกนวนช่อง VHF/UHF พร้อมกัน
   - ติ๊กเปิด/ปิดช่อง, เพิ่มช่องความถี่ใหม่, ลบช่อง หรือกรองเฉพาะ `VHF` / `UHF` / `All`
   - ตั้งเวลา **Dwell** (เวลาหยุดฟังต่อช่อง), **Retune Settle** (เวลารอ KrakenSDR ปรับเฟสหลังเปลี่ยนช่อง), และ **Hold on Signal** (หยุดค้างเมื่อพบสัญญาณเพื่อตัดพิกัดและส่งเข้า ATAK ให้แม่นยำก่อนเลื่อนไปช่องถัดไป)
4. **แท็บ `ATAK CoT`:**
   - นำเข้า Data Package `.zip`/`.p12`, ตั้งค่า Multicast/Unicast/TAK Server, กด **Send Test CoT** และตรวจสอบแพ็กเก็ต **CoT 2.0 XML** แบบสดๆ
5. **แท็บ `Area`:**
   - เลือกจังหวัด Preset ของไทย หรือเลื่อนแผนที่ไปยังพื้นที่ปฏิบัติงานจริงแล้วกด **Use Current Map Center → Save Area & Recenter** เพื่อบันทึกพิกัดเริ่มต้นถาวร

---

## 10. การทดสอบระบบก่อนออกภาคสนามด้วย 3-Station Simulator

ก่อนนำเครื่องออกภาคสนาม แนะนำให้ทดสอบระบบทั้งหมดด้วย Simulator ในตัว:

1. เปิดแท็บ **`Area`** → เลือกจังหวัด/พื้นที่ที่จะไปปฏิบัติงานจริงแล้วกด **Save Area & Recenter**
2. กดปุ่ม **`Start 3-Station Sim`** ด้านบน → จะเห็น 2 สถานีประจำที่ (`DF-ALPHA`, `DF-BRAVO`) + 1 สถานีรถเคลื่อนที่ (`DF-CHARLIE-MOB`) พร้อมเส้น LOB และเป้าหมายตัดพิกัดบนแผนที่
3. **ทดสอบคลิกย้ายเป้าหมาย:** คลิกจุดใดก็ได้บนแผนที่เพื่อย้ายเครื่องส่งจำลอง ดูความแม่นยำของวงรี 95% และตรวจสอบว่าหมุดขึ้นบนแอป ATAK จริง
4. **ทดสอบการตัด Multipath:** เข้าแท็บ **`Simulator`** → เลือก `Inject Multipath Glitch = Station 3 (+35°)` → จะเห็นเส้นของสถานี 3 กลายเป็นเส้นประสีแดงและระบบยังตัดพิกัดจาก 2 สถานีที่เหลือได้แม่นยำ
5. **ทดสอบ Auto Frequency Scanner ข้ามย่าน:** ในแท็บ **`Simulator`** ติ๊กเปิด **`Multi-Emitter Scan Test (VHF 145 + UHF 433.92)`** แล้วกดปุ่ม **`Auto Scan`** → จะเห็นทั้ง 3 สถานีสแกนวนและหยุดล็อกเป้า (`HOLDING`) ทั้งย่าน VHF และ UHF คนละพิกัด พร้อมส่งทั้ง 2 เป้าหมายเข้า ATAK

---

## 11. การแก้ไขปัญหาที่พบบ่อยภาคสนาม (Troubleshooting)

| อาการที่พบ | สาเหตุที่เป็นไปได้ | วิธีแก้ไข |
| :--- | :--- | :--- |
| **มีเส้น LOB ครบ 3 สถานี แต่ไม่ขึ้นหมุดเป้าหมาย** | 1. ความถี่แต่ละสถานีไม่ตรงกัน (> 50 kHz)<br>2. เส้นไม่ตัดกัน (มุมเพี้ยนเกิน 18° หรือย้อนหลัง)<br>3. ค่า Confidence ต่ำกว่า `min_confidence` | กดปุ่ม **Sync 3 Stations** ใหม่, ตรวจ `cal_offset_deg` และ `invert_doa` ของแต่ละสถานี, ตรวจว่าเสาไม่ได้อยู่ติดโลหะ |
| **สถานีขึ้นเตือน `DRIFT (COMP)` สีแดง** | Raspberry Pi บูตออฟไลน์ไม่มี GPS Lock และไม่ได้ซิงค์ NTP | ตรวจสอบเสา GPS (`bash deploy/setup_gps_timesync.sh --verify`) และตรวจว่า Central Server เปิด `chrony` แล้ว (ระหว่างนี้ระบบจะชดเชยเวลาให้ชั่วคราว) |
| **เป้าหมายแกว่งไปมาในเมือง** | สัญญาณสะท้อนตึก (Multipath) | ย้ายเสาขึ้นที่สูงโล่ง, ลด `smoothing_alpha` (เช่น `0.25`) หรือปรับ `confirm_hits: 3` ใน `server.yaml` |
| **Web Dashboard เห็นเป้าหมาย แต่ใน ATAK ไม่ขึ้น** | 1. มือถือ ATAK อยู่คนละวง WiFi/VLAN (Multicast ข้ามไม่ได้)<br>2. นาฬิกามือถือ ATAK ไม่ตรงกับเซิร์ฟเวอร์ (CoT Stale หมดอายุ) | เปลี่ยนไปใช้ **UDP Unicast** ระบุ IP เครื่อง ATAK ตรงๆ หรือใช้ **TAK Server**, ตรวจสอบเวลาของมือถือ ATAK และกด **Send Test CoT** |
| **นำเข้า `.zip`/`.p12` ไม่ผ่าน (decrypt error)** | รหัสผ่าน `.p12` ไม่ใช่ `atakatak` และไม่ได้ระบุใน `.pref` | พิมพ์รหัสผ่านของไฟล์ `.p12` ลงในช่อง `Password (opt)` แล้วกด Import ใหม่อีกครั้ง |
| **ค่า DoA ย่าน UHF แตกออกหลายยอด / ผิดทิศ** | ระยะห่างเสาอากาศ UCA กว้างเกิน `0.5λ` (Spatial Aliasing) | ลดระยะห่างเสา UCA ให้อยู่ที่ ~`0.24–0.27 m` สำหรับย่าน UHF 420–470 MHz และอัปเดต `ant_spacing_m` ให้ตรงกับระยะจริง |

---

## 12. รายการอุปกรณ์และงบประมาณประมาณการ (Bill of Materials)

*(อ้างอิงอัตราแลกเปลี่ยน ~34 บาท/USD ณ ธ.ค. 2026 — ราคาอาจเปลี่ยนแปลงตามร้านค้า ค่าจัดส่ง และภาษีนำเข้า)*

### 12.1 อุปกรณ์ฝั่งสถานีรับสัญญาณ (ต้องใช้ **3 ชุด**)

| ลำดับ | รายการอุปกรณ์ | ราคาต่อ 1 สถานี (บาท) | รวม 3 สถานี (บาท) | หมายเหตุ |
| :---: | :--- | :---: | :---: | :--- |
| 1 | **KrakenSDR** (5-Channel Coherent SDR) | ~25,500 – 30,000 | **76,500 – 90,000** | ราคาหน้าเว็บ ~USD 749 (รวมส่ง+ภาษีนำเข้า ~28k–30k) |
| 2 | **ชุดสายอากาศ 5 ต้น + สาย Coax ยาวเท่ากัน**<br>• แบบของแท้ KrakenRF (`KRAKENANT-01`)<br>• แบบประกอบเองในไทย (เสา VHF/UHF 5 ต้น + ฐานแม่เหล็ก + สาย RG316/LMR195 ยาวเท่ากัน) | <br>~8,800 – 10,000<br>~3,000 – 5,000 | <br>**26,400 – 30,000**<br>**9,000 – 15,000** | <br>Krakentenna ~USD 258/ชุด<br>ประหยัดลงมาก แต่ต้องตัดสาย Coax ทั้ง 5 เส้นยาวเท่ากันเป๊ะ |
| 3 | **Raspberry Pi 5 (4GB)** + Active Cooler + PSU 5V 5A + เคส + MicroSD 64GB | ~4,500 – 5,500 | **13,500 – 16,500** | ถ้าใช้ Pi 4 (4GB) ประหยัดลง ~1,000 บาท/ชุด |
| 4 | **แหล่งจ่ายไฟแยกสำหรับ KrakenSDR** (Adapter USB-C 5V 3A+ หรือ Buck 5V 5A) | ~500 – 800 | **1,500 – 2,400** | **จำเป็น** ต้องแยกไฟเลี้ยง KrakenSDR ออกจาก Pi |
| 5 | **โมดูล GPS สำหรับซิงค์เวลา + พิกัด**<br>• UART **u-blox NEO-M8N** (+ เสา + ขา 1PPS)<br>• หรือ USB GPS **u-blox VK-162** | <br>~350 – 550<br>~450 – 1,200 | <br>**1,050 – 1,650**<br>**1,350 – 3,600** | <br>NEO-M8N ต่อ GPIO 18 ได้ Stratum-1 (<10 µs)<br>VK-162 เสียบ USB จบ (~10–50 ms) |
| 6 | **4G Router / Pocket WiFi** (ต่อ VPN กลับเซิร์ฟเวอร์) | ~1,200 – 2,500 | **3,600 – 7,500** | เช่น TP-Link / GL.iNet 4G |
| 7 | **อุปกรณ์ภาคสนาม** (กล่องกันน้ำ IP65, โครงยึดเสา UCA, แบต LiFePO4 12V 20Ah สำหรับจุดไม่มีไฟบ้าน) | ~2,500 – 5,000 | **7,500 – 15,000** | ปรับลดได้หากติดตั้งประจำที่ที่มีไฟบ้าน |

### 12.2 เซิร์ฟเวอร์กลาง เครือข่าย และเครื่องแสดงผล ATAK (**1 ชุด**)

| ลำดับ | รายการอุปกรณ์ | ราคาประมาณการ (บาท) | หมายเหตุ |
| :---: | :--- | :---: | :--- |
| 8 | **Central Fusion Server**<br>• Mini PC (Intel N100, RAM 8–16GB) ตั้งศูนย์ควบคุม<br>• หรือเช่า Cloud VPS | <br>**5,500 – 7,500**<br>*(~250 – 450 บาท/เดือน)* | รันทั้ง Fusion Server, Web Dashboard และ OpenTAKServer ได้ในเครื่องเดียว |
| 9 | **เครื่องแสดงผล ATAK** (มือถือ/แท็บเล็ต Android) | **0 – 12,000** | แอป **ATAK-CIV ฟรี** ใช้เครื่อง Android ที่มีอยู่แล้วได้ทันที |
| 10 | **ซิมเน็ต 4G/5G รายปี** (สำหรับ 3 สถานี) | **~3,600 – 5,400 / ปี** | ~1,200–1,800 บาท/ซิม/ปี (ระบบส่งแค่ข้อมูล DoA ใช้เน็ตน้อยมาก) |
| 11 | **ซอฟต์แวร์ระบบ** (โปรเจคนี้ + `krakensdr_doa` + OpenTAKServer + Tailscale VPN) | **0 บาท (ฟรี)** | Open-source ทั้งหมด (Tailscale ฟรีสูงสุด 100 เครื่อง) |

### 12.3 สรุปงบประมาณรวมทั้งระบบ (3 สถานี + ส่วนกลาง)

| แพ็กเกจ | รายละเอียด | งบรวมประมาณการ |
| :--- | :--- | :---: |
| **ชุดประหยัด / ประกอบเสาเอง** | KrakenSDR x3 + ประกอบชุดเสา VHF/UHF เอง + Pi 5 4GB + NEO-M8N + Cloud VPS + มือถือ ATAK เดิม | **~120,000 – 135,000 บาท** |
| **ชุดมาตรฐานครบเครื่อง (พร้อมออกสนาม)** | KrakenSDR x3 + เสาแท้ `KRAKENANT-01` x3 + Pi 5 + GPS + 4G Router + แบตสนาม/กล่องกันน้ำ + Mini PC กลาง | **~165,000 – 185,000 บาท** |

> **ทิปส์ประหยัดงบสำหรับย่าน VHF + UHF:** แนะนำสั่งซื้อ **KrakenSDR เฉพาะตัวเครื่อง 3 ตัว** แล้วจัดทำชุดเสาอากาศในไทย (ชุด VHF 5 ต้น + ชุด UHF 5 ต้น พร้อมสาย Coax LMR-195/RG-316 ตัดความยาวเท่ากัน) จะรองรับทั้ง 2 ย่านได้ในงบที่ถูกกว่าซื้อชุดเสาแท้ 1 ย่านครับ

---

## 13. ฟีเจอร์ภาคสนามขั้นสูง v0.2.0 (Tactical Field Suite)

### 13.1 2D Kalman Filter (ติดตามเป้าหมายเคลื่อนที่ + ส่งทิศทางเข้า ATAK)
- ระบบเปิดใช้งาน `use_kalman_filter: true` เป็นค่าเริ่มต้นใน `server.yaml` เพื่อประมาณค่าตำแหน่งพร้อมเวกเตอร์ความเร็ว (`speed_mps`) และทิศทาง (`course_deg`) ของเป้าหมายที่กำลังเคลื่อนที่ (เช่น รถยนต์/เรือ/โดรน)
- เมื่อเป้าหมายเคลื่อนที่เร็วกว่า `0.8 m/s` จะแสดง **ลูกศรทิศทาง (Velocity Arrow)** บน Web Dashboard และส่งแท็ก `<track course="..." speed="..."/>` เข้า ATAK เพื่อให้หมุดเป้าหมายชี้หัวไปตามทิศทางการเคลื่อนที่จริง

### 13.2 1-Click Field Calibration Wizard (คาริเบรตมุมเสา 3 สถานีในคลิกเดียว)
1. กดแท็บ **`Setup`** → หัวข้อ **1-Click Field Calibration Wizard**
2. ตั้งวิทยุอ้างอิงที่ทราบพิกัดแน่นอน (หรือกดปุ่ม **Pick Ref on Map** แล้วคลิกจุดอ้างอิงบนแผนที่) และกดส่งคลื่นค้างไว้ 3–5 วินาที
3. กดปุ่ม **Preview** เพื่อตรวจสอบมุมเพี้ยน (`delta_deg`) และค่าชดเชยใหม่ (`new_cal_offset_deg`) ของทั้ง 3 สถานี
4. กด **Apply & Save to Pi** ระบบจะส่งคำสั่ง `calibrate` ผ่าน WebSocket ไปปรับค่า `cal_offset_deg` แบบเรียลไทม์และบันทึกลงไฟล์ `station.yaml` ของ Raspberry Pi ทั้ง 3 เครื่องให้อัตโนมัติ (ข้ามการรีบูต)

### 13.3 2D Likelihood Heatmap Overlay
- กดปุ่ม **`Heatmap`** บนแถบเครื่องมือด้านบนเพื่อแสดงแผนที่ความร้อน (2D Probability Heatmap) ของจุดตัดสัญญาณจากทั้ง 3 สถานี ช่วยให้มองเห็นพื้นที่น่าจะเป็นและแยกแยะผลจากสัญญาณสะท้อนตึก (Multipath) ได้ง่ายขึ้น

### 13.4 Watchlist Frequencies + Geofence Polygons + แจ้งเตือน Telegram / Webhook
- เปิดแท็บ **`Alerts`**:
  - **Watchlist:** เพิ่มความถี่เป้าหมายเฝ้าระวังพร้อมช่วง Tolerance (เช่น `168.275 MHz ± 0.05 MHz`)
  - **Geofence:** กดปุ่ม **Draw Geofence on Map** → คลิกวาดกรอบหลายเหลี่ยม (Polygon) บนแผนที่ → กด **Finish & Save**
  - เมื่อเป้าหมายตรงตามเงื่อนไข ระบบจะยกระดับหมุดใน ATAK เป็น **Hostile (`a-h-G-E-S`)** อัตโนมัติ แสดงแถบแจ้งเตือนพร้อมเสียง Beep บนหน้าจอ และยิงแจ้งเตือนเข้า **Telegram Bot** (`bot_token` + `chat_id`) หรือ **Webhook URL** (พร้อมระบบ Cooldown ป้องกันข้อความซ้ำ)

### 13.5 Mission Recorder, Timeline Replay & KML/KMZ Export
- กดปุ่ม **`REC`** ด้านบน (หรือเปิดแท็บ **`Mission`**) เพื่อเริ่มบันทึกภารกิจลงโฟลเดอร์ `data/missions/`
- หลังจบภารกิจ กด **Stop REC** → เลือกภารกิจในแท็บ **`Mission`** แล้วกด **Replay** เพื่อย้อนดูเหตุการณ์บนแผนที่พร้อมแถบ **Timeline Scrubber** ปรับความเร็วได้ `1x / 2x / 5x`
- กด **KMZ** หรือ **KML** (ทั้งจากภารกิจที่บันทึกหรือจากหน้าจอ Live) เพื่อส่งออกตำแหน่งสถานี, เป้าหมาย, เส้นทางเคลื่อนที่ และวงรี 95% ไปเปิดใน **Google Earth** หรือนำเข้า **ATAK** ได้ทันที

### 13.6 พิกัด MGRS + สถานะเครื่อง Raspberry Pi + แผนที่ออฟไลน์ (MBTiles)
- **พิกัด MGRS:** แปลงพิกัดจาก WGS84 เป็น MGRS อัตโนมัติ (เช่น `47P PR 62474 21284`) แสดงบนการ์ดสถานี/เป้าหมายพร้อมปุ่ม **Copy** และแนบไปในช่อง Remarks ของ ATAK CoT
- **Pi System Health Monitor:** Edge Agent อ่านอุณหภูมิ CPU (`°C`), โหลด CPU (`%`), RAM (`%`) และ Uptime ของ Raspberry Pi ส่งกลับมาแสดงบนการ์ดสถานีในแท็บ **`Ops`** (แจ้งเตือนสีส้มเมื่อ >65°C และสีแดงเมื่อ >75°C)
- **แผนที่ออฟไลน์ (MBTiles & Local Tile Cache):**
  - แผนที่บน Web Dashboard โหลดผ่านเซิร์ฟเวอร์กลาง (`/tiles/{z}/{x}/{y}.png`) ตามลำดับ: **1. ไฟล์ `.mbtiles`** → **2. แคชบนดิสก์ (`data/tiles/`)** → **3. โหลดออนไลน์พร้อมแคชอัตโนมัติ** → **4. กริดสีเข้มออฟไลน์ (Tactical Offline Grid)**
  - สำหรับภารกิจพื้นที่อับสัญญาณ 100% สามารถอัปโหลดไฟล์แผนที่ **`.mbtiles`** (สร้างจาก QGIS / Mobile Atlas Creator) ได้ที่แท็บ **`Setup`** → **Offline Map Tiles** หรือตั้งค่า `offline_mbtiles_path` ใน `server.yaml` และสลับโหมดเป็น Offline Only ได้ทันที

### 13.7 โหมด 1-Kraken Mobile / Multi-Point DF (มีเครื่องเดียวก็ตัดพิกัดได้)
สำหรับช่วงเริ่มต้นที่ยังมี **KrakenSDR เพียง 1 ตัว** สามารถเปิดใช้งานโหมดนี้เพื่อตัดพิกัดเป้าหมายจริงขึ้น ATAK ได้ทันที:
1. เปิดแท็บ **`Ops`** → การ์ด **1-Kraken Mobile / Multi-Point DF** → ติ๊กถูก **Enable 1-Kraken Mode** (หรือตั้ง `single_station_mode: true` ใน `server.yaml`)
2. **กรณีติดรถเคลื่อนที่ (`mode: mobile` + GPS):** เพียงขับรถผ่านพื้นที่ห่างกันทุก `80 เมตร` (ปรับค่า Spacing / Window ได้) ระบบจะเก็บจุดอ้างอิง (`P1, P2, P3...`) และวาดเส้นมุมทิศประบนแผนที่ เมื่อมี ≥ 2 จุดจะคำนวณจุดตัดพิกัด, วงรี 95%, Heatmap และส่งเข้า ATAK อัตโนมัติ
3. **กรณีย้ายจุดตั้งเสาด้วยตนเอง:** กดปุ่ม **Pin Point** เพื่อล็อกเส้นมุมทิศที่จุดปัจจุบัน แล้วย้ายเครื่องไปจุดถัดไปที่ห่าง ≥ 80–200 เมตร แล้วกด Pin อีกรอบ (เมื่อจบเป้าหมายกด **Clear Pts** เพื่อเริ่มจุดใหม่)
4. **ทดสอบจำลองก่อนออกถนน:** กดปุ่ม **Test 1-Kraken Sim** เพื่อดูรถจำลอง 1 คัน (`DF-SOLO-MOB`) วิ่งเก็บจุดอ้างอิงและตัดพิกัดเป้าหมายได้ทันที
5. เมื่อในอนาคตเพิ่มเครื่องครบ 2–3 สถานี ระบบจะสลับไปใช้ข้อมูลจากหลายสถานีจริงโดยอัตโนมัติ (หรือติ๊กปิดโหมด 1-Kraken ได้ทันที)

### 13.8 Site Deployment Planner (ออกแบบจุดตั้งสถานีภาคสนามก่อนออกพื้นที่จริง)
เปิดแท็บ **`Plan`** บน Web Dashboard เพื่อวางแผนการติดตั้งทั้ง 3 สถานีบนแผนที่จริงล่วงหน้า:
1. เลื่อนแผนที่ไปยังพื้นที่ปฏิบัติงาน ใส่ **Target Freq (MHz)** และระยะฐาน **Baseline (km)** แล้วกด **Auto Triangle** (หรือกด **+ Add Site** เพื่อคลิกวางเองทีละจุด)
2. **ลากหมุดสีเขียวของแต่ละสถานีบนแผนที่** ไปวางบนอาคาร/เนินสูง/ถนนจริง แล้วปรับ **ความสูงเสาอากาศ (`Ant H`)** ของแต่ละจุด ระบบจะคำนวณใหม่แบบเรียลไทม์:
   - **กริดความแม่นยำ 2 มิติ (CEP/GDOP):** สีเขียว (<250 ม.) → สีฟ้า (<500 ม.) → สีเหลือง/ส้ม → สีแดง (จุดบอด/GDOP สูง) พร้อมเกรด (`EXCELLENT / GOOD / FAIR / POOR`) และคำเตือนหากวางใกล้เส้นตรงหรือห่างเกินระยะคลื่น
   - **วงระยะสายตาวิทยุ (RLOS Rings):** แสดงขอบเขตพื้นที่รับสัญญาณของแต่ละสถานีตามความสูงเสาจริง
   - **UCA 5-Antenna Blueprint:** แสดงรัศมีวงกลม (ซม.), ระยะห่างระหว่างเสา (ซม.) และย่านความถี่ปลอดภัยที่ไม่เกิด Spatial Aliasing
3. **What-If Target Probe & Terrain Elevation Profile (เช็คภูเขาบังคลื่นด้วย SRTM):**
   - กดปุ่ม **Probe Target** แล้วคลิกจุดเป้าหมายสมมติบนแผนที่ ระบบจะวาด **วงรี 95% Error Ellipse คาดการณ์**, ดึงความสูงภูมิประเทศจริงตลอดเส้นทางมาวาด **กราฟหน้าตัดภูเขา (SVG Terrain Profile)** พร้อมขอบเขต **1st Fresnel Zone** และคำนวณค่าการลดทอนคลื่น (**ITU-R P.526 Knife-Edge Diffraction Loss, dB**)
   - บนแผนที่จะวาดเส้นแนวคลื่นจากทุกสถานี: **สีเขียวทึบ (`CLEAR`)**, **สีส้มประ (`FRESNEL_PARTIAL`)**, หรือ **สีแดงประ (`BLOCKED`)** พร้อมหมุดสามเหลี่ยมสีแดง (`▲`) ระบุยอดเขาและพิกัด MGRS ที่บังคลื่นจริง
   - **ใช้งานออฟไลน์ 100% ด้วยไฟล์ SRTM `.hgt`:** อัปโหลดไฟล์ SRTM1/SRTM3 (`.hgt` หรือ `.hgt.zip` เช่น `N13E100.hgt`, `N18E098.hgt` ซึ่งใช้ไฟล์เดียวกับ DTED/SRTM ของ ATAK ได้) ในช่อง **Offline SRTM** หรือวางไว้ในโฟลเดอร์ `data/srtm/`
4. **ส่งออกพร้อมออกสนามในคลิกเดียว:**
   - **Download `station.yaml` (.zip):** ได้ไฟล์ `kraken-1_station.yaml` .. `kraken-3_station.yaml` ที่กรอกพิกัด/ความสูง/ระยะเสาพร้อมใช้ + สคริปต์ `install_commands.sh` + ใบสรุปพิกัด MGRS (`deployment_briefing.txt`)
   - **Export ATAK Plan (.kmz):** นำไปเปิดใน **ATAK / Google Earth** เพื่อให้แต่ละชุดปฏิบัติการใช้นำทางไปยังพิกัดจุดตั้งเสาได้ตรงจุด



