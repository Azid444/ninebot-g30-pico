"""Desktop interface for the Ninebot G30 Pico programmer."""
import contextlib
from concurrent.futures import Future
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk
import webbrowser

import inspect_g30 as controller
import preflight


BG, PANEL, EDGE = '#101419', '#171e25', '#303b46'
INK, MUTED, ACCENT = '#edf2f7', '#a6b5c3', '#6ee7ca'
MONO = 'Consolas' if sys.platform == 'win32' else 'DejaVu Sans Mono'
FONT = 'Segoe UI' if sys.platform == 'win32' else 'DejaVu Sans'


class Cancelled(Exception):
    pass


class Interface:
    """Bridge blocking programmer prompts to the UI thread."""
    def __init__(self, events):
        self.events = events

    def request(self, event, *args):
        answer = Future()
        self.events.put((event, args, answer))
        return answer.result()

    def choose(self, *, downgrade, restore):
        return self.request('actions', downgrade, restore)

    def ask(self, prompt):
        return self.request('prompt', prompt)

    def write(self, text):
        if text:
            self.events.put(('log', (text,), None))
        return len(text)

    def flush(self):
        pass


class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.answer = None
        self.busy = False
        self.log_file = None
        self.pc = tk.StringVar(value='Not checked')
        self.pico = tk.StringVar(value='Not checked')
        self.esc = tk.StringVar(value='Not scanned')
        self.status = tk.StringVar(value='Run the PC check or connect a prepared Pico.')
        root.configure(bg=BG)
        root.title('G30 Pico Programmer')
        root.geometry('1050x735')
        root.minsize(930, 685)
        root.protocol('WM_DELETE_WINDOW', self.close)

        self.style = ttk.Style(root)
        self.style.theme_use('clam')
        self.style.configure('Vertical.TScrollbar', background=EDGE, troughcolor=BG,
                             bordercolor=BG, lightcolor=EDGE, darkcolor=EDGE, arrowcolor=MUTED)
        self.style.configure('Horizontal.TProgressbar', background=ACCENT, troughcolor=EDGE,
                             bordercolor=EDGE, lightcolor=ACCENT, darkcolor=ACCENT, thickness=5)
        main = tk.Frame(root, bg=BG, padx=31, pady=24)
        main.pack(fill='both', expand=True)
        heading = tk.Frame(main, bg=BG)
        heading.pack(fill='x')
        self.label(heading, 'G30 Pico Programmer', 25, bold=True, bg=BG).pack(side='left')
        self.button(heading, 'Wiring guide ↗', self.open_guide).pack(side='right')
        self.label(main, 'Ninebot MAX G30   /   Raspberry Pi Pico · SWD', 11, color=MUTED, bg=BG).pack(anchor='w', pady=(4, 20))

        cards = tk.Frame(main, bg=BG)
        cards.pack(fill='x')
        for i, (title, value) in enumerate((('WINDOWS SETUP', self.pc), ('PICO USB', self.pico), ('CONTROLLER', self.esc))):
            cards.grid_columnconfigure(i, weight=1, uniform='cards')
            card = self.card(cards)
            card.grid(row=0, column=i, sticky='ew', padx=(0, 9) if i < 2 else (0, 0))
            self.label(card, title, 9, color=MUTED, bold=True).pack(anchor='w')
            self.label(card, value, 13, color=ACCENT, bold=True).pack(anchor='w', pady=(7, 0))

        columns = tk.Frame(main, bg=BG)
        columns.pack(fill='both', expand=True, pady=(15, 13))
        self.left = self.card(columns)
        self.left.configure(width=252)
        self.left.pack(side='left', fill='y', padx=(0, 12))
        self.left.pack_propagate(False)
        self.label(self.left, 'Controller session', 14, bold=True).pack(anchor='w')
        self.label(self.left, 'Stock DRV 1.6.3', 11, color=ACCENT).pack(anchor='w', pady=(4, 15))
        self.controls = []
        for title, mode, action in (
            ('Check PC', 'pc', preflight_task),
            ('Set up Pico', 'setup', probe_setup_task),
            ('Check Pico USB', 'pico', lambda ui: controller.main(probe_only=True)),
            ('Scan controller', 'esc', scan_task),
        ):
            button = self.button(self.left, title, lambda m=mode, a=action: self.start(m, a),
                                 primary=mode == 'esc', width=21)
            button.pack(fill='x', pady=(0, 8))
            self.controls.append(button)
        self.prompt = tk.Frame(self.left, bg=PANEL)
        self.prompt.pack(fill='x', pady=(8, 0))

        log_card = self.card(columns)
        log_card.pack(side='left', fill='both', expand=True)
        self.label(log_card, 'Diagnostic log', 14, bold=True).pack(anchor='w', pady=(0, 11))
        log_area = tk.Frame(log_card, bg=BG, highlightthickness=1, highlightbackground=EDGE)
        log_area.pack(fill='both', expand=True)
        scrollbar = ttk.Scrollbar(log_area)
        scrollbar.pack(side='right', fill='y')
        self.log = tk.Text(log_area, bg=BG, fg=INK, selectbackground=EDGE, relief='flat', borderwidth=0,
                           font=(MONO, 10), wrap='word', padx=12, pady=9, width=48, height=12,
                           yscrollcommand=scrollbar.set, state='disabled')
        self.log.pack(side='left', fill='both', expand=True)
        scrollbar.configure(command=self.log.yview)
        self.log.tag_configure('muted', foreground=MUTED)
        self.log.tag_configure('error', foreground='#ffa996')
        self.append('Check the PC with the scooter disconnected.\nScan only after matching your board and wiring to the guide.\n', 'muted')
        self.progress = ttk.Progressbar(main, maximum=100)
        self.progress.pack(fill='x')
        self.label(main, self.status, 10, color=MUTED, bg=BG).pack(anchor='w', pady=(8, 0))
        root.after(40, self.poll)

    @staticmethod
    def card(parent):
        return tk.Frame(parent, bg=PANEL, padx=15, pady=13, highlightthickness=1, highlightbackground=EDGE)

    @staticmethod
    def label(parent, text, size, *, color=INK, bold=False, bg=PANEL, **options):
        content = {'textvariable': text} if isinstance(text, tk.Variable) else {'text': text}
        return tk.Label(parent, **content, font=(FONT, size, 'bold' if bold else 'normal'),
                        bg=bg, fg=color, justify='left', **options)

    @staticmethod
    def button(parent, text, command, *, primary=False, **options):
        return tk.Button(parent, text=text, command=command, font=(FONT, 10, 'bold'),
                         bg=ACCENT if primary else EDGE, fg=BG if primary else INK,
                         activebackground='#98f5de' if primary else '#43546a',
                         activeforeground=BG if primary else INK, disabledforeground='#8593a0',
                         relief='flat', padx=9, pady=6, highlightthickness=1,
                         highlightbackground=PANEL, highlightcolor=ACCENT, takefocus=True, **options)

    def open_guide(self):
        webbrowser.open('https://github.com/Azid444/ninebot-g30-pico#run-on-windows-11-x64')

    def append(self, text, tag=None):
        self.log.configure(state='normal')
        self.log.insert('end', text, tag or ())
        self.log.see('end')
        self.log.configure(state='disabled')

    def start(self, mode, action):
        if self.busy:
            return
        logs = controller.ROOT / 'logs'
        try:
            logs.mkdir(exist_ok=True)
            self.log_file = (logs / (controller.stamp() + '-ui.txt')).open('w', encoding='utf-8')
        except OSError as exc:
            self.append(f'Could not create diagnostic log: {exc}\n', 'error')
            return
        self.busy = True
        for button in self.controls:
            button.configure(state='disabled')
        indicator = {'pc': self.pc, 'setup': self.pico, 'pico': self.pico, 'esc': self.esc}[mode]
        indicator.set('Checking…')
        self.progress['value'] = 0
        self.status.set('Working…')
        self.append(f'\nLog saved to {self.log_file.name}\n', 'muted')
        threading.Thread(target=self.work, args=(action, indicator, mode), daemon=True).start()

    def work(self, action, indicator, mode):
        adapter = Interface(self.events)
        result = 'Ready'
        try:
            with contextlib.redirect_stdout(adapter), contextlib.redirect_stderr(adapter):
                action(adapter)
        except Cancelled:
            result = 'Cancelled'
        except Exception as exc:
            result = 'Check failed'
            self.events.put(('error', (f'{type(exc).__name__}: {exc}\n',), None))
        self.events.put(('finish', (indicator, mode, result), None))

    def poll(self):
        try:
            for _ in range(150):
                event, args, answer = self.events.get_nowait()
                if event == 'log' or event == 'error':
                    text = args[0]
                    self.append(text, 'error' if event == 'error' else None)
                    if self.log_file is not None:
                        try:
                            self.log_file.write(text)
                            self.log_file.flush()
                        except OSError as exc:
                            self.append(f'Unable to write diagnostic log: {exc}\n', 'error')
                            with contextlib.suppress(OSError):
                                self.log_file.close()
                            self.log_file = None
                    page = re.match(r'Programming page (\d+)/(\d+)', text)
                    if page:
                        current, total = map(int, page.groups())
                        self.status.set(f'Programming page {current} of {total}. Keep USB and bench power connected.')
                        self.progress['value'] = 100 * (current - 1) / total
                elif event == 'finish':
                    self.finish(*args)
                else:
                    self.answer = answer
                    if event == 'actions':
                        self.show_actions(*args)
                    else:
                        self.show_prompt(*args)
        except queue.Empty:
            pass
        finally:
            self.root.after(40, self.poll)

    def show_actions(self, downgrade, restore):
        self.esc.set('STM32 candidate')
        self.pico.set('Connected')
        for button in self.controls:
            button.pack_forget()
        self.status.set('Controller scan complete. Read the report before choosing an action.')
        for text, choice, enabled in (('Back up only', 'b', True), ('Downgrade to 1.6.3', 'd', downgrade),
                                      ('Restore backup', 'r', restore), ('End session', '', True)):
            button = self.button(self.prompt, text, lambda value=choice: self.respond(value))
            button.pack(fill='x', pady=(0, 6))
            if not enabled:
                button.configure(state='disabled')

    def show_prompt(self, prompt):
        self.status.set('Waiting for confirmation. Read the instructions in the log.')
        self.append(prompt.strip() + '\n', 'muted')
        self.label(self.prompt, prompt.strip(), 10, wraplength=214).pack(anchor='w')
        field = tk.Entry(self.prompt, bg=BG, fg=INK, insertbackground=INK, relief='flat', font=(MONO, 11))
        field.pack(fill='x', pady=7, ipady=5)
        field.bind('<Return>', lambda _: self.respond(field.get()))
        field.focus_set()
        actions = tk.Frame(self.prompt, bg=PANEL)
        actions.pack(fill='x')
        self.button(actions, 'Continue', lambda: self.respond(field.get()), primary=True).pack(side='left')
        self.button(actions, 'Cancel', self.cancel).pack(side='right')

    def respond(self, value):
        answer, self.answer = self.answer, None
        for child in self.prompt.winfo_children():
            child.destroy()
        if value is None:
            answer.set_exception(Cancelled())
        else:
            answer.set_result(value)

    def cancel(self):
        self.respond(None)

    def finish(self, indicator, mode, result):
        if result == 'Ready':
            self.progress['value'] = 100
        if mode == 'esc':
            indicator.set('Session ended' if result == 'Ready' else result)
            self.status.set('Power down the isolated bench before disconnecting. See the diagnostic log.')
        else:
            indicator.set(result)
            self.status.set('Check complete.' if result == 'Ready' else 'See the diagnostic log.')
        if self.log_file is not None:
            self.log_file.close()
            self.log_file = None
        for button in self.controls:
            button.pack(fill='x', pady=(0, 8), before=self.prompt)
            button.configure(state='normal')
        self.busy = False

    def close(self):
        if self.busy:
            self.status.set('Finish the current step or cancel the prompt before closing.')
        else:
            self.root.destroy()


def preflight_task(ui):
    preflight.check(controller.ROOT)


def scan_task(ui):
    preflight.check(controller.ROOT, allow_recovery=True)
    controller.main(interaction=ui)


def probe_setup_task(ui):
    if sys.platform != 'win32':
        raise OSError('Pico setup is available on Windows.')
    print('Follow the BOOTSEL and INSTALL prompts in the Pico setup window.')
    script = Path(__file__).resolve().with_name('setup.ps1')
    subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                    str(script), '-ProbeSetupOnly'], creationflags=subprocess.CREATE_NEW_CONSOLE,
                   check=True)
    controller.main(probe_only=True)


if __name__ == '__main__':
    window = tk.Tk()
    App(window)
    window.mainloop()
