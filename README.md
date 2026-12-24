# WebKVM

用 USB 擷取卡（MS2130 / MS2131）加 CH340‑CH9329 連接線，透過瀏覽器控制另一台電腦。

```
被控電腦 ── HDMI ──▶ 擷取卡 (YUYV) ──USB3──▶ 本機 ffmpeg (H.264) ──WebSocket──▶ 瀏覽器 (WebCodecs)
                       └─ (HDMI 音訊) ──────▶ 本機 ffmpeg (Opus)  ──WebSocket──▶ 瀏覽器 (Web Audio)
被控電腦 ◀─ Mic-in ── USB 音效卡 ◀─ 本機 ffmpeg (Opus→PCM) ◀──WebSocket── 瀏覽器（麥克風，選用）
被控電腦 ◀─ USB HID ── CH9329 ◀─ UART ─ CH340 ◀── USB ── 本機 ◀──WebSocket── 瀏覽器（鍵盤/滑鼠）
```

## 需求

- Linux、Python ≥ 3.11、`ffmpeg`、`v4l2-ctl`（v4l-utils）、`openssl`
- Python 套件：`aiohttp`、`pyserial`（`pacman -S python-aiohttp python-pyserial` 或 `uv sync`）
- 使用者需在 `video`（擷取卡）與 `uucp`（Arch）/ `dialout`（Debian 系）群組
- 預設使用 Intel QSV AV1：需要支援 AV1 編碼的 Intel GPU、oneVPL / Intel 媒體驅動，以及含 `av1_qsv` 的 ffmpeg；瀏覽器須支援 AV1 WebCodecs 解碼。
- `[video] encoder` 可設為 `qsv`（預設 AV1）、`vaapi`（H.264）、`libx264`（H.264），或 `auto`（VAAPI，不可用時改用 libx264）。QSV 裝置由 `qsv_device` 指定。

### 擷取卡

只使用 **YUYV 4:2:2 未壓縮** 擷取，避開擷取卡內建 MJPEG 的壓縮失真；因此需要能在 USB3 下輸出 YUYV 1080p60 的
MS2130 / MS2131。MS2109（USB2）的 YUYV 頻寬不足，不支援。

## 執行

```bash
cd ~/webkvm
python3 -m webkvm            # 或 uv run -m webkvm
```

第一次啟動會在終端機印出隨機產生的登入密碼，之後可改：

```bash
python3 -m webkvm passwd
```

開啟 `https://<本機 IP>:8443`。憑證是自簽的，第一次需在瀏覽器中接受警告。
WebCodecs 只在 HTTPS（或 localhost）下可用，所以請不要關掉 TLS，除非前面另有 HTTPS 反向代理。
使用反向代理時，請讓代理設定 `X-Forwarded-For`，並在 `[server] trusted_proxies` 填入代理連過來的位址；
否則所有連線都會被當成代理的 IP，任何人登入失敗 5 次就會把所有人鎖在外面。

設定檔：複製 `config.example.toml` 為 `config.toml`。密碼雜湊、憑證與 WebUI 中調整的影像設定都存在 `data/`。

## 使用

- **點一下畫面** 開始擷取鍵盤與滑鼠；離開畫面（失去焦點）時會自動放開所有按鍵。
- **絕對滑鼠**：本機游標在哪，被控端游標就在哪。BIOS 或部分遊戲不支援絕對座標時改用 **相對滑鼠**（Pointer Lock，按 Esc 解除）。
- **全螢幕** 時會鎖定鍵盤（Chromium），Esc、Alt+Tab、Win 鍵也會送到被控端；長按 Esc 離開全螢幕。
- **聲音**：按工具列的「聲音」開啟被控端 HDMI 音訊（瀏覽器規定需點擊後才能播放），偏好會記在瀏覽器中。
- **麥克風**：按「麥克風」把瀏覽器的麥克風送到被控端。需要一個本機輸出裝置接到被控端的麥克風輸入
  （例如 USB 音效卡耳機孔 → 3.5 mm 線 → 被控端 Mic-in），並在 `config.toml` 的 `[mic] device` 指定；
  未設定時按鈕停用。同時只能有一個瀏覽器使用，新開的會接手。不會自動恢復開啟。
- **手機 / 平板**：自動改用觸控介面，其餘設定收在右上角「選單」。
  - 按「⌨」叫出系統鍵盤；只能輸入 ASCII，中文請用被控端的輸入法。
  - `Ctrl` / `Shift` / `Alt` / `Win` 點一下只對下一個鍵（或點按）有效，連點兩下鎖定，再點一下解除。
    「Fn」展開 F1–F12 等功能鍵，「⋯」是常用組合鍵；方向鍵等可長按連發。
  - 單指滑動移動游標、輕點左鍵、雙指輕點右鍵、雙指滑動捲動、輕點後立刻再按住可拖曳。
    選單中可改為「直接點按」：點哪裡就按哪裡，滑動即拖曳。
- **貼上文字** 以 US 鍵盤配置逐字輸入，只支援 ASCII。
- **防休眠**：開啟後，被控端超過 `[hid] jiggle_interval` 秒（預設 60）沒有收到任何輸入時，把滑鼠右移 1 單位再移回，
  游標位置不變。由伺服器執行，關閉瀏覽器後仍持續；按住按鍵或滑鼠鍵時不會觸發。開關會保存，重啟後沿用。
- 工具列可切換擷取裝置、YUYV 解析度/更新率與位元率，會立即套用並保存。
- **自動位元率**（預設關閉）：網路壅塞時自動降低位元率，順暢一段時間後再慢慢調回，以選定的位元率為上限。
  每次調整都要重啟編碼器，畫面會短暫停頓，且影響所有觀看者；多人觀看時以網路狀況最好的人為準。
- 狀態列的「影像」變黃表示網路壅塞，滑鼠停在上面可看排隊延遲；fps 旁的 ms 是與伺服器的往返時間。
  畫面變暗表示內容已過時（連線中斷或沒有新影格）。
- 分頁切到背景 10 秒後會暫停影像以節省頻寬，回來時自動恢復；聲音不受影響。

## 設計說明

- **影像**：ffmpeg 從 V4L2 讀 YUYV → Intel QSV `av1_qsv` → IVF 輸出；也可選 VAAPI `h264_vaapi` 或 libx264 ultrafast/zerolatency，輸出 Annex‑B。
  伺服器以 IVF 標頭（AV1）或 AUD（H.264）切出每個影格，加上 9 位元組標頭（flags + 時間戳）後經 WebSocket 送出；瀏覽器用 `VideoDecoder` 解碼後畫到 canvas。
  沒有觀看者 5 秒後停止 ffmpeg，釋放擷取卡；ffmpeg 超過 5 秒沒有輸出（剛啟動時 10 秒）會自動重啟。
  瀏覽器不支援 AV1 時，只要它在線就改用 H.264（VAAPI，不可用時 libx264），所有觀看者一起切換。
- **流量控制**：TCP 變慢時資料會堆在系統緩衝區裡，延遲可以累積到好幾秒。因此瀏覽器每收到一個影格就回報，
  伺服器發現未確認的影格比平常的往返時間多等 150 ms 就先停送；排隊超過 250 ms 的影格直接略過，
  等網路清空後再從新的關鍵影格繼續。
- **關鍵影格**：平常 10 秒才一個，新觀看者加入、略過影格或解碼錯誤時才透過 ffmpeg 的 stdin 指令即時產生，
  靜止畫面因此省下許多頻寬。ffmpeg 不支援時自動改回固定間隔（`[video] gop`）。
- **重新連線**：每秒 ping 一次，太久沒有回應就換新連線，重試間隔由 0.25 秒逐步增加到 5 秒；
  網路恢復或回到分頁時立即重試。有資料卻解不出畫面時會重建解碼器。
- **音訊**：ffmpeg 從 ALSA 讀擷取卡的 48 kHz 立體聲 → Opus 20 ms 封包 → Ogg 輸出到 stdout，伺服器拆出 Opus 封包送出；
  瀏覽器以 `AudioDecoder` 解碼後排入 Web Audio，維持約 60 ms 緩衝，超過 300 ms 就重新對齊以免延遲累積。
  沒有人開聲音時不會啟動音訊擷取。
- **麥克風**：瀏覽器以 AudioWorklet 取 PCM → `AudioEncoder` 編成 Opus 單聲道 20 ms 封包送出；伺服器把每個封包包成一頁 Ogg
  寫進 ffmpeg 的 stdin，解碼後輸出到 ALSA 或 PulseAudio/PipeWire（`pulse:<sink>`，緩衝 60 ms）。
  pipe 緩衝縮到 4 KB，輸出跟不上時直接丟封包，避免延遲累積；建議使用 `pulse:`，ALSA 輸出本身最多約有 0.7 秒緩衝。
- **HID**：CH9329 協定（`57 AB addr cmd len data sum`），所有序列埠 I/O 在單一執行緒上；
  滑鼠移動會合併成最新一筆，避免序列埠塞車。按住的按鍵依連線分開記錄，一個分頁斷線不會放開其他分頁按住的鍵；
  按著按鍵的瀏覽器超過 3 秒沒有回應時自動放開。每秒查詢一次晶片狀態（被控端 USB 連線、Num/Caps/Scroll 燈號）。
- **安全**：scrypt 雜湊密碼、記憶體內 session（重啟伺服器需重新登入）、Cookie `HttpOnly; Secure; SameSite=Strict`、
  WebSocket 與 POST 檢查 Origin、同一 IP（IPv6 為同一 /64）5 分鐘內失敗 5 次即鎖定。登出或 session 到期時，
  會關閉該 session 的所有 WebSocket，並丟棄它尚未送出的鍵盤滑鼠輸入。

## 授權

BSD 2-Clause License，見 [LICENSE](LICENSE)。
