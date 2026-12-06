import cv2
import numpy as np
import os

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "input.mp4")   # <- укажите точное имя вашего файла
DST = os.path.join(BASE, "output.mp4")
BG_COLOR = (0, 0, 0)
THRESH = 30
N_SAMPLES = 50

cap = cv2.VideoCapture(SRC)
if not cap.isOpened():
    raise SystemExit("НЕ удалось открыть видео: " + SRC +
                     "\nПроверьте имя файла и путь (лучше без кириллицы).")

fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
print("Открыто:", SRC, "| кадров:", total, "| размер:", w, h)

# --- Проход 1: модель фона последовательным чтением (без seek) ---
store = []
step = max(1, total // N_SAMPLES) if total > 0 else 25
idx = 0
while True:
    ok, fr = cap.read()
    if not ok:
        break
    if idx % step == 0:
        store.append(fr.astype(np.float32))
    idx += 1

if not store:
    raise SystemExit("Не прочитано ни одного кадра. Проверьте кодек/путь.")
print("Кадров для модели фона:", len(store))
bg = np.median(np.array(store), axis=0).astype(np.uint8)

# --- Проход 2: обработка ---
cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
out = cv2.VideoWriter(DST, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
if not out.isOpened():
    raise SystemExit("Не удалось создать выходной файл " + DST)

processed = 0
while True:
    ok, frame = cap.read()
    if not ok:
        break
    diff = cv2.absdiff(frame, bg)
    mask = (diff.sum(axis=2) < THRESH * 3).astype(np.uint8)
    mask = cv2.medianBlur(mask, 5)
    res = frame.copy()
    res[mask == 1] = BG_COLOR
    out.write(res)
    processed += 1
    if processed % 200 == 0:
        print("Обработано кадров:", processed)

cap.release()
out.release()
print("Готово:", DST, "| всего кадров:", processed)
