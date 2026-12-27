import json
import sys
import tkinter as tk
from tkinter import filedialog

root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
if sys.argv[1] == 'directory':
    result = filedialog.askdirectory(title='选择修复结果保存位置', parent=root)
else:
    result = list(filedialog.askopenfilenames(title='选择图片或视频，可多选', parent=root,
        filetypes=[('图片和视频', '*.png *.jpg *.jpeg *.webp *.mp4 *.mkv *.mov *.avi *.webm *.m4v'), ('所有文件', '*.*')]))
root.destroy()
sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
