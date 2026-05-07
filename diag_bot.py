#!/usr/bin/env python3
"""
TelegramDiagBot — легковесный бот для диагностики и мониторинга ПК/Ноутбука.

Команды:
  /start          — приветствие
  /help           — справка
  /diag           — диагностика (Температуры CPU/GPU, память, диск)
  /logs           — последние строки лога
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

LOG_TAIL_LINES = 40

class BotError(Exception):
    pass

class TelegramDiagBot:
    def __init__(self, config_path: str) -> None:
        self.config = self._load_json(config_path)

        self.token: str = self.config["telegram_bot_token"]
        self.allowed_chat_id: int = int(self.config["allowed_chat_id"])
        self.poll_timeout: int = int(self.config.get("poll_timeout_seconds", 25))
        self.min_free_disk_gb: float = float(self.config.get("min_free_disk_gb", 10))

        # --- Рабочие директории ---
        self.work_dir = Path(self.config.get("work_dir", "./bot_data")).expanduser()
        self.runtime_dir = self.work_dir / "runtime"
        self.log_path = self.runtime_dir / "bot.log"
        self.offset_path = self.runtime_dir / "offset.txt"

        for d in (self.work_dir, self.runtime_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Вспомогательные функции и логирование
    # ------------------------------------------------------------------
    def _load_json(self, path: str) -> Dict[str, Any]:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _read_offset(self) -> int:
        if self.offset_path.exists():
            try:
                return int(self.offset_path.read_text(encoding="utf-8").strip())
            except Exception:
                return 0
        return 0

    def _write_offset(self, value: int) -> None:
        self.offset_path.write_text(str(value), encoding="utf-8")

    def _log(self, message: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {message}"
        print(line, flush=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _log_tail(self, n: int = LOG_TAIL_LINES) -> str:
        if not self.log_path.exists():
            return "(лог пустой)"
        with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-n:]).strip() or "(лог пустой)"

    # ------------------------------------------------------------------
    # Telegram API
    # ------------------------------------------------------------------
    def tg(self, method: str, *, params=None, timeout: int = 120) -> Any:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        try:
            r = requests.post(url, data=params, timeout=timeout)
            data = r.json()
        except Exception as e:
            raise BotError(f"Telegram API сетевая ошибка: {e}")
        if not data.get("ok"):
            raise BotError(f"Telegram API {method} вернул ошибку: {data}")
        return data["result"]

    def tg_get_updates(self, offset: int) -> List[Dict[str, Any]]:
        return self.tg(
            "getUpdates",
            params={"offset": offset, "timeout": self.poll_timeout},
            timeout=self.poll_timeout + 15,
        )

    def send_message(self, chat_id: int, text: str) -> None:
        try:
            self.tg("sendMessage", params={"chat_id": chat_id, "text": text})
        except Exception as e:
            self._log(f"send_message failed: {e}")

    # ------------------------------------------------------------------
    # Диагностика (Сохранено из оригинального кода)
    # ------------------------------------------------------------------
    def _get_temperatures(self) -> str:
        lines: List[str] = []

        # --- GPU через pynvml ---
        try:
            import pynvml
            pynvml.nvmlInit()
            for i in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                name = pynvml.nvmlDeviceGetName(handle)
                temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
                mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                used_mb = mem_info.used // (1024 * 1024)
                total_mb = mem_info.total // (1024 * 1024)
                icon = "🟢" if temp < 70 else "🟡" if temp < 85 else "🔴"
                lines.append(f"  {icon} GPU {name}: {temp}°C  VRAM: {used_mb}/{total_mb} MB")
            pynvml.nvmlShutdown()
        except ImportError:
            lines.append("  ⚠️ GPU: pip install nvidia-ml-py3")
        except pynvml.NVMLError:
            # NVML не найден — пробуем nvidia-smi напрямую
            try:
                import subprocess
                r = subprocess.run(
                    ["nvidia-smi",
                     "--query-gpu=name,temperature.gpu,memory.used,memory.total",
                     "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=8
                )
                for line in r.stdout.strip().splitlines():
                    parts = [x.strip() for x in line.split(",")]
                    if len(parts) >= 4:
                        name, temp, mem_used, mem_total = parts[0], parts[1], parts[2], parts[3]
                        t = int(temp)
                        icon = "🟢" if t < 70 else "🟡" if t < 85 else "🔴"
                        lines.append(f"  {icon} GPU {name}: {t}°C  VRAM: {mem_used}/{mem_total} MB")
            except Exception as e2:
                lines.append(f"  ❌ GPU: nvidia-smi тоже не сработал: {e2}")
        except Exception as e:
            lines.append(f"  ❌ GPU: {e}")

        # --- CPU через PowerShell WMI (Windows only) ---
        try:
            import subprocess
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-WmiObject MSAcpi_ThermalZoneTemperature -Namespace root/wmi "
                 "| Select-Object -ExpandProperty CurrentTemperature"],
                capture_output=True, text=True, timeout=10
            )
            values = [v.strip() for v in r.stdout.strip().splitlines() if v.strip().isdigit()]
            if values:
                temps = [(int(v) - 2732) / 10.0 for v in values]
                avg = sum(temps) / len(temps)
                max_t = max(temps)
                icon = "🟢" if max_t < 70 else "🟡" if max_t < 85 else "🔴"
                lines.append(f"  {icon} CPU: avg {avg:.0f}°C  max {max_t:.0f}°C")
            else:
                # WMI пустой — пробуем OpenHardwareMonitor / LibreHardwareMonitor через WMI
                r2 = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "Get-WmiObject -Namespace root/LibreHardwareMonitor -Class Sensor "
                     "| Where-Object { $_.SensorType -eq 'Temperature' -and $_.Name -like '*CPU*' } "
                     "| Select-Object Name, Value"],
                    capture_output=True, text=True, timeout=10
                )
                out = r2.stdout.strip()
                if out:
                    for line in out.splitlines():
                        line = line.strip()
                        if line and "Name" not in line and "----" not in line:
                            lines.append(f"  🌡 CPU (OHM): {line}")
                else:
                    lines.append(
                        "  ⚠️ CPU: температура недоступна.\n"
                        "  Установи LibreHardwareMonitor и запусти его в фоне:\n"
                        "  https://github.com/LibreHardwareMonitor/LibreHardwareMonitor"
                    )
        except Exception as e:
            lines.append(f"  ❌ CPU: {e}")

        return "\n".join(lines) if lines else "  ❌ Данные недоступны"

    def diag_text(self) -> str:
        lines: List[str] = ["🔧 Диагностика системы:"]
        try:
            usage = shutil.disk_usage(self.work_dir)
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            icon = "✅" if free_gb >= self.min_free_disk_gb else "⚠️"
            lines.append(f"  {icon} Системный диск: {free_gb:.1f} GB / {total_gb:.0f} GB")
        except Exception as e:
            lines.append(f"  ❌ Диск: {e}")

        lines.append("")
        lines.append("🌡 Температуры и загрузка:")
        lines.append(self._get_temperatures())
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Команды и обработка сообщений
    # ------------------------------------------------------------------
    HELP_TEXT = (
        "📋 Команды:\n"
        "/start — приветствие\n"
        "/diag — диагностика ПК (температуры, VRAM, диск)\n"
        "/logs — последние строки лога\n"
        "/help — эта справка"
    )

    def handle_command(self, chat_id: int, text: str) -> None:
        parts = text.strip().split()
        cmd = parts[0].lower().split("@")[0]

        if cmd == "/start":
            self.send_message(chat_id, "👋 Привет!\nЯ бот для мониторинга твоего ПК.\n\n" + self.HELP_TEXT)
        elif cmd == "/help":
            self.send_message(chat_id, self.HELP_TEXT)
        elif cmd == "/diag":
            self.send_message(chat_id, self.diag_text())
        elif cmd == "/logs":
            tail = self._log_tail(LOG_TAIL_LINES)
            if len(tail) > 3900:
                tail = "...(обрезано)...\n" + tail[-3800:]
            self.send_message(chat_id, f"📄 Лог:\n\n{tail}")
        else:
            self.send_message(chat_id, f"❓ Неизвестная команда.\n{self.HELP_TEXT}")

    def handle_message(self, message: Dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        if chat_id != self.allowed_chat_id:
            return

        text = (message.get("text", "") or "").strip()
        if text.startswith("/"):
            self.handle_command(chat_id, text)
        else:
            self.send_message(chat_id, "ℹ️ Используй /diag для получения статуса ПК.")

    # ------------------------------------------------------------------
    # Главный цикл
    # ------------------------------------------------------------------
    def run(self) -> None:
        offset = self._read_offset()
        self._log("Diagnostic Bot started")
        self.send_message(self.allowed_chat_id, "🤖 Бот-диагност запущен. /diag — проверка статуса.")
        while True:
            try:
                updates = self.tg_get_updates(offset)
                for upd in updates:
                    offset = upd["update_id"] + 1
                    self._write_offset(offset)
                    message = upd.get("message") or upd.get("edited_message")
                    if not message:
                        continue
                    try:
                        self.handle_message(message)
                    except Exception as e:
                        c = int(message["chat"]["id"])
                        if c == self.allowed_chat_id:
                            self.send_message(c, f"❌ Ошибка обработки команды: {e}")
                        self._log(f"Message processing error: {e}")
                time.sleep(1)
            except KeyboardInterrupt:
                self._log("Bot stopped")
                break
            except Exception as e:
                self._log(f"Main loop error: {e}")
                time.sleep(5)

def main() -> None:
    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.json"
    if not Path(config_path).exists():
        print(f"Ошибка: {config_path} не найден", file=sys.stderr)
        sys.exit(1)
    TelegramDiagBot(config_path).run()

if __name__ == "__main__":
    main()