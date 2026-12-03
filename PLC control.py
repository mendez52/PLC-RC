"""Desktop PLC client with a built-in virtual PLC for local testing."""

from PIL import Image
import customtkinter as ctk
from tkinter import BooleanVar, messagebox
import logging
import threading

from snap7.client import Client
from snap7.server import Server
from snap7.type import Areas, Parameter, SrvArea
from snap7.util import (
    get_bool,
    get_dint,
    get_int,
    get_real,
    get_time,
    set_bool,
    set_dint,
    set_int,
    set_real,
)

logging.getLogger("snap7").setLevel(logging.WARNING)

VIRTUAL_HOST = "127.0.0.1"
VIRTUAL_PORT = 102
VIRTUAL_RACK = 0
VIRTUAL_SLOT = 1
DB_COUNT = 11
DB_SIZE = 1024
IO_SIZE = 64
TIMER_DB = 1
COUNTER_DB = 2
SAMPLE_DB = 3
TIMER_MARK = b"TM"
COUNTER_MARK = b"CT"
POLL_MS = 500

client = Client()
plc_lock = threading.Lock()
session_host = ""
main_window = None


def parse_int(value, default=None):
    """Parse a text field. Blank uses default; other text must be a whole number."""
    text = value.strip()
    if text == "":
        if default is None:
            raise ValueError("empty")
        return default
    try:
        return int(text)
    except ValueError as exc:
        raise ValueError("not a number") from exc


def center_window(window):
    window.update_idletasks()
    width = window.winfo_width()
    height = window.winfo_height()
    x = (window.winfo_screenwidth() // 2) - (width // 2)
    y = (window.winfo_screenheight() // 2) - (height // 2)
    window.geometry(f"{width}x{height}+{x}+{y}")


def set_icon(window):
    try:
        window.iconbitmap("images/service.ico")
    except Exception:
        pass


def load_photo(path, size):
    image = Image.open(path)
    return ctk.CTkImage(light_image=image, dark_image=image, size=size)


def run_on_ui(window, callback):
    def invoke():
        try:
            if window.winfo_exists():
                callback()
        except Exception:
            logging.exception("UI update failed")

    try:
        window.after(0, invoke)
    except Exception:
        pass


def run_plc(window, work, on_success=None, on_error=None):
    """Run a PLC call off the UI thread. work() is executed while plc_lock is held."""

    def worker():
        try:
            with plc_lock:
                result = work()
        except Exception as exc:
            def fail(err=exc):
                if on_error:
                    on_error(err)
                else:
                    messagebox.showerror("PLC error", str(err))

            run_on_ui(window, fail)
            return

        def ok(value=result):
            if on_success:
                on_success(value)

        run_on_ui(window, ok)

    threading.Thread(target=worker, daemon=True).start()


def start_poll(window, read, apply, interval_ms=POLL_MS):
    """Poll the PLC without blocking the interface. apply(data, error) runs on the UI thread."""
    state = {"busy": False, "active": True}

    def stop(event=None):
        if event is None or event.widget is window:
            state["active"] = False

    window.bind("<Destroy>", stop, add="+")

    def tick():
        if not state["active"]:
            return
        try:
            alive = window.winfo_exists()
        except Exception:
            return
        if not alive:
            state["active"] = False
            return
        if state["busy"]:
            window.after(interval_ms, tick)
            return
        state["busy"] = True

        def success(data):
            state["busy"] = False
            if not state["active"]:
                return
            try:
                apply(data, None)
            except Exception:
                logging.exception("Poll update failed")
            if state["active"]:
                try:
                    window.after(interval_ms, tick)
                except Exception:
                    state["active"] = False

        def failure(err):
            state["busy"] = False
            if not state["active"]:
                return
            try:
                apply(None, err)
            except Exception:
                logging.exception("Poll error update failed")
            if state["active"]:
                try:
                    window.after(interval_ms, tick)
                except Exception:
                    state["active"] = False

        run_plc(window, read, success, failure)

    tick()
    return state


class VirtualPlc:
    """Local snap7 server with DB0-DB10, markers, and process image already filled."""

    def __init__(self):
        self.server = None
        self.dbs = {}
        self.markers = bytearray(IO_SIZE)
        self.inputs = bytearray(IO_SIZE)
        self.outputs = bytearray(IO_SIZE)

    @property
    def running(self):
        return self.server is not None and self.server.running

    def start(self):
        if self.running:
            return
        server = Server(log=False)
        server.host = VIRTUAL_HOST
        self.dbs = {}
        for number in range(DB_COUNT):
            buffer = bytearray(DB_SIZE)
            self.dbs[number] = buffer
            server.register_area(SrvArea.DB, number, buffer)
        self.markers = bytearray(IO_SIZE)
        self.inputs = bytearray(IO_SIZE)
        self.outputs = bytearray(IO_SIZE)
        server.register_area(SrvArea.MK, 0, self.markers)
        server.register_area(SrvArea.PE, 0, self.inputs)
        server.register_area(SrvArea.PA, 0, self.outputs)
        self._fill_samples()
        server.start(VIRTUAL_PORT)
        self.server = server

    def stop(self):
        if self.server is not None:
            try:
                self.server.stop()
            except Exception:
                logging.exception("Could not stop the virtual PLC")
            self.server = None

    def _fill_samples(self):
        self.dbs[0][0:18] = b"IFMCP VIRTUAL PLC"

        timer = self.dbs[TIMER_DB]
        timer[0:2] = TIMER_MARK
        set_dint(timer, 4, 5000)
        set_dint(timer, 8, 1200)

        counter = self.dbs[COUNTER_DB]
        counter[0:2] = COUNTER_MARK
        set_int(counter, 2, 100)
        set_int(counter, 4, 25)

        sample = self.dbs[SAMPLE_DB]
        sample[0] = 0b00000101
        set_int(sample, 2, 42)
        set_dint(sample, 4, 1000)
        set_real(sample, 8, 3.14)

        self.inputs[0] = 0b00000011
        set_int(self.inputs, 2, 20000)
        self.outputs[0] = 0b00000101
        set_int(self.outputs, 4, 13824)
        self.markers[0] = 0b00000001


virtual_plc = VirtualPlc()


def shutdown():
    try:
        with plc_lock:
            if client.get_connected():
                client.disconnect()
    except Exception:
        logging.exception("Could not disconnect the PLC client")
    virtual_plc.stop()


def read_matching(db_number, size, signature):
    try:
        data = client.db_read(db_number, 0, size)
    except Exception as exc:
        message = str(exc).lower()
        missing = ("out of range", "invalid", "not available", "not found", "refused")
        if any(part in message for part in missing):
            return []
        raise
    if data[:2] == signature:
        return [(db_number, bytearray(data))]
    try:
        client.db_read(db_number, size, 1)
    except Exception:
        return [(db_number, bytearray(data))]
    return []


def discover_blocks(kind):
    signature = TIMER_MARK if kind == "timer" else COUNTER_MARK
    size = 16 if kind == "timer" else 6
    last = 11 if session_host.startswith("127.") else 33
    previous = client.get_param(Parameter.RecvTimeout)
    client.set_param(Parameter.RecvTimeout, 400)
    found = []
    try:
        for db_number in range(last):
            try:
                data = client.db_read(db_number, 0, size)
            except Exception:
                continue
            exact = False
            if data[:2] != signature:
                try:
                    client.db_read(db_number, size, 1)
                except Exception:
                    exact = True
            if data[:2] == signature or exact:
                found.append((db_number, bytearray(data)))
    finally:
        client.set_param(Parameter.RecvTimeout, previous)
    return found


def format_dump(data, base):
    lines = []
    for index in range(0, len(data), 16):
        chunk = data[index:index + 16]
        hex_part = " ".join(f"{byte:02X}" for byte in chunk)
        text = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in chunk)
        lines.append(f"{base + index:04X}  {hex_part:<47}  {text}")
    return "\n".join(lines)


def describe_bytes(data, base):
    lines = [f"Read {len(data)} byte(s) from offset {base}."]
    if len(data) >= 1:
        bits = "".join("1" if data[0] & (1 << bit) else "0" for bit in range(7, -1, -1))
        lines.append(f"BYTE  @{base}: {data[0]}    bits {bits}")
    if len(data) >= 2:
        lines.append(f"INT   @{base}: {get_int(data, 0)}")
    if len(data) >= 4:
        lines.append(f"INT   @{base + 2}: {get_int(data, 2)}")
        lines.append(f"DINT  @{base}: {get_dint(data, 0)}")
    if len(data) >= 8:
        lines.append(f"DINT  @{base + 4}: {get_dint(data, 4)}")
    if len(data) >= 12:
        lines.append(f"REAL  @{base + 8}: {get_real(data, 8):.4f}")
    return "\n".join(lines)


def make_toplevel(title, geometry):
    window = ctk.CTkToplevel(connectapp, fg_color="#ffffff")
    window.title(title)
    window.geometry(geometry)
    window.resizable(True, True)
    window.focus_force()
    window.grab_set()
    center_window(window)
    return window


def open_timer_window():
    window = make_toplevel("PLC Timer", "900x560")
    ctk.CTkLabel(
        window,
        text="Sample timer is DB1. Preset time (PT) is at byte 4 and elapsed time (ET) is at byte 8.",
        text_color="black",
    ).pack(anchor="w", padx=20, pady=(16, 4))
    status = ctk.CTkLabel(window, text="Reading the sample timer...", text_color="black")
    status.pack(anchor="w", padx=20)
    tools = ctk.CTkFrame(window, fg_color="transparent")
    tools.pack(fill="x", padx=20, pady=8)
    body = ctk.CTkScrollableFrame(window, fg_color="transparent")
    body.pack(fill="both", expand=True, padx=12, pady=(0, 12))
    poll = {"state": None}

    def render(found):
        if poll["state"] is not None:
            poll["state"]["active"] = False
        for child in body.winfo_children():
            child.destroy()
        if not found:
            status.configure(text="No timer data blocks were found.")
            return
        status.configure(text=f"Showing {len(found)} timer data block(s).")
        labels = {}
        for db_number, data in found:
            labels[db_number] = add_timer_row(window, body, db_number, get_time(data, 4), get_time(data, 8))

        def read():
            rows = []
            for db_number in labels:
                data = client.read_area(Areas.DB, db_number, 0, 16)
                rows.append((db_number, get_time(data, 4), get_time(data, 8)))
            return rows

        def apply(rows, error):
            if error is not None:
                status.configure(text=f"Read error: {error}")
                return
            for db_number, preset, elapsed in rows:
                label = labels.get(db_number)
                if label is not None and label.winfo_exists():
                    label.configure(text=f"Timer DB{db_number}\nPT: {preset}\nET: {elapsed}")

        poll["state"] = start_poll(window, read, apply)

    def load_sample():
        run_plc(
            window,
            lambda: read_matching(TIMER_DB, 16, TIMER_MARK),
            render,
            lambda err: status.configure(text=f"Could not read the sample timer: {err}"),
        )

    def scan():
        status.configure(text="Scanning data blocks...")
        run_plc(
            window,
            lambda: discover_blocks("timer"),
            render,
            lambda err: status.configure(text=f"Scan failed: {err}"),
        )

    ctk.CTkButton(tools, text="Scan for timer DBs", command=scan).pack(side="left")
    load_sample()


def add_timer_row(window, parent, db_number, preset, elapsed):
    row = ctk.CTkFrame(parent, fg_color="#f7f7f7", corner_radius=8)
    row.pack(fill="x", pady=6, padx=8)
    label = ctk.CTkLabel(row, text=f"Timer DB{db_number}\nPT: {preset}\nET: {elapsed}", justify="left", text_color="black")
    label.pack(side="left", padx=12, pady=10)
    entry = ctk.CTkEntry(row, width=150, placeholder_text="PT milliseconds")
    entry.pack(side="left", padx=8)

    def apply_preset():
        text = entry.get().strip()
        if not text:
            messagebox.showerror("Error", "Enter a PT value. The field cannot be left empty.")
            return
        try:
            value = int(text)
        except ValueError:
            messagebox.showerror("Error", "PT must be a whole number of milliseconds.")
            return
        if not -2147483648 <= value <= 2147483647:
            messagebox.showerror("Error", "PT must fit in a 32-bit TIME value.")
            return

        def work():
            payload = bytearray(4)
            set_dint(payload, 0, value)
            client.write_area(Areas.DB, db_number, 4, payload)
            return value

        def ok(written):
            messagebox.showinfo("Success", f"PT of timer DB{db_number} set to {written} ms.")

        run_plc(window, work, ok, lambda err: messagebox.showerror("Error", f"Failed to set PT for timer DB{db_number}:\n{err}"))

    ctk.CTkButton(row, text="Set PT", width=90, command=apply_preset).pack(side="left", padx=(0, 12))
    return label


def open_counter_window():
    window = make_toplevel("PLC Counter", "900x560")
    ctk.CTkLabel(
        window,
        text="Sample counter is DB2. Preset value (PV) is at byte 2 and current value (CV) is at byte 4.",
        text_color="black",
    ).pack(anchor="w", padx=20, pady=(16, 4))
    status = ctk.CTkLabel(window, text="Reading the sample counter...", text_color="black")
    status.pack(anchor="w", padx=20)
    tools = ctk.CTkFrame(window, fg_color="transparent")
    tools.pack(fill="x", padx=20, pady=8)
    body = ctk.CTkScrollableFrame(window, fg_color="transparent")
    body.pack(fill="both", expand=True, padx=12, pady=(0, 12))
    poll = {"state": None}

    def render(found):
        if poll["state"] is not None:
            poll["state"]["active"] = False
        for child in body.winfo_children():
            child.destroy()
        if not found:
            status.configure(text="No counter data blocks were found.")
            return
        status.configure(text=f"Showing {len(found)} counter data block(s).")
        labels = {}
        for db_number, data in found:
            labels[db_number] = add_counter_row(
                window, body, db_number, get_int(data, 2), get_int(data, 4)
            )

        def read():
            rows = []
            for db_number in labels:
                data = client.read_area(Areas.DB, db_number, 0, 6)
                rows.append((db_number, get_int(data, 2), get_int(data, 4)))
            return rows

        def apply(rows, error):
            if error is not None:
                status.configure(text=f"Read error: {error}")
                return
            for db_number, preset, current in rows:
                label = labels.get(db_number)
                if label is not None and label.winfo_exists():
                    label.configure(text=f"Counter DB{db_number}\nPV: {preset}\nCV: {current}")

        poll["state"] = start_poll(window, read, apply)

    def load_sample():
        run_plc(
            window,
            lambda: read_matching(COUNTER_DB, 6, COUNTER_MARK),
            render,
            lambda err: status.configure(text=f"Could not read the sample counter: {err}"),
        )

    def scan():
        status.configure(text="Scanning data blocks...")
        run_plc(
            window,
            lambda: discover_blocks("counter"),
            render,
            lambda err: status.configure(text=f"Scan failed: {err}"),
        )

    ctk.CTkButton(tools, text="Scan for counter DBs", command=scan).pack(side="left")
    load_sample()


def add_counter_row(window, parent, db_number, preset, current):
    row = ctk.CTkFrame(parent, fg_color="#f7f7f7", corner_radius=8)
    row.pack(fill="x", pady=6, padx=8)
    label = ctk.CTkLabel(
        row,
        text=f"Counter DB{db_number}\nPV: {preset}\nCV: {current}",
        justify="left",
        text_color="black",
    )
    label.pack(side="left", padx=12, pady=10)
    entry = ctk.CTkEntry(row, width=120, placeholder_text="PV")
    entry.pack(side="left", padx=8)

    def apply_preset():
        text = entry.get().strip()
        if not text:
            messagebox.showerror("Error", "Enter a PV value. The field cannot be left empty.")
            return
        try:
            value = int(text)
        except ValueError:
            messagebox.showerror("Error", "PV must be a whole number.")
            return
        if not -32768 <= value <= 32767:
            messagebox.showerror("Error", "PV must fit in a 16-bit INT.")
            return

        def work():
            payload = bytearray(2)
            set_int(payload, 0, value)
            client.write_area(Areas.DB, db_number, 2, payload)

        run_plc(
            window,
            work,
            lambda _result: messagebox.showinfo("Success", f"PV of counter DB{db_number} set to {value}."),
            lambda err: messagebox.showerror("Error", f"Failed to set PV for counter DB{db_number}:\n{err}"),
        )

    def reset_counter():
        def work():
            client.write_area(Areas.DB, db_number, 4, (0).to_bytes(2, byteorder="big"))

        run_plc(
            window,
            work,
            lambda _result: messagebox.showinfo("Reset complete", f"Counter DB{db_number} has been reset."),
            lambda err: messagebox.showerror("Reset error", f"Could not reset counter DB{db_number}:\n{err}"),
        )

    ctk.CTkButton(row, text="Set PV", width=80, command=apply_preset).pack(side="left", padx=4)
    ctk.CTkButton(row, text="Reset", width=80, command=reset_counter).pack(side="left", padx=(4, 12))
    return label


def open_control_panel():
    window = make_toplevel("Control panel", "900x640")
    status = ctk.CTkLabel(window, text="Sample image: 8 digital inputs and outputs. Analog words start at the addresses below.", text_color="black")
    status.pack(anchor="w", padx=20, pady=(16, 6))

    setup = ctk.CTkFrame(window, fg_color="#f7f7f7")
    setup.pack(fill="x", padx=20, pady=6)
    fields = {}
    form = [
        ("digital_inputs", "Digital inputs", "8"),
        ("analog_inputs", "Analog inputs", "1"),
        ("input_address", "Input address", "2"),
        ("digital_outputs", "Digital outputs", "8"),
        ("analog_outputs", "Analog outputs", "1"),
        ("output_address", "Output address", "4"),
    ]
    for column, (key, label, preset) in enumerate(form):
        ctk.CTkLabel(setup, text=label, text_color="black").grid(row=0, column=column, padx=8, pady=(8, 0))
        entry = ctk.CTkEntry(setup, width=120, justify="center")
        entry.insert(0, preset)
        entry.grid(row=1, column=column, padx=8, pady=(4, 10))
        fields[key] = entry

    board = ctk.CTkScrollableFrame(window, fg_color="transparent")
    board.pack(fill="both", expand=True, padx=12, pady=8)
    poll = {"state": None}

    def show_panel():
        try:
            counts = {key: parse_int(entry.get(), default=0) for key, entry in fields.items()}
        except ValueError:
            messagebox.showerror("Error", "Enter whole numbers only. Leave a field blank to use 0.")
            return
        if min(counts.values()) < 0:
            messagebox.showerror("Error", "Values cannot be negative.")
            return
        if counts["digital_outputs"] > 256 or counts["digital_inputs"] > 256:
            messagebox.showerror("Error", "Use 256 digital inputs or outputs or fewer.")
            return
        if counts["analog_outputs"] > 32 or counts["analog_inputs"] > 32:
            messagebox.showerror("Error", "Use 32 analog inputs or outputs or fewer.")
            return
        if not any((
            counts["digital_inputs"],
            counts["digital_outputs"],
            counts["analog_inputs"],
            counts["analog_outputs"],
        )):
            messagebox.showerror("Error", "Enter at least one input or output. Blank fields are treated as 0.")
            return

        if poll["state"] is not None:
            poll["state"]["active"] = False
        for child in board.winfo_children():
            child.destroy()

        output_buttons = []
        output_wrap = ctk.CTkFrame(board, fg_color="#f7f7f7")
        output_wrap.pack(fill="x", pady=6, padx=8)
        ctk.CTkLabel(output_wrap, text="Digital outputs", text_color="black").pack(anchor="w", padx=8, pady=(8, 4))
        output_grid = ctk.CTkFrame(output_wrap, fg_color="transparent")
        output_grid.pack(fill="x", padx=8, pady=(0, 8))
        for index in range(counts["digital_outputs"]):
            button = ctk.CTkButton(output_grid, text=f"Q{index}: OFF", width=120, command=lambda index=index: toggle_output(index, counts["digital_outputs"]))
            button.grid(row=index // 4, column=index % 4, padx=5, pady=5)
            output_buttons.append(button)

        analog_outputs = []
        analog_inputs = []
        if counts["analog_outputs"] or counts["analog_inputs"]:
            analog_wrap = ctk.CTkFrame(board, fg_color="#f7f7f7")
            analog_wrap.pack(fill="x", pady=6, padx=8)
            ctk.CTkLabel(analog_wrap, text="Analog words", text_color="black").pack(anchor="w", padx=8, pady=(8, 4))
            for index in range(counts["analog_outputs"]):
                label = ctk.CTkLabel(analog_wrap, text=f"Analog output QW{index}: --", text_color="black")
                label.pack(anchor="w", padx=12, pady=2)
                analog_outputs.append(label)
            for index in range(counts["analog_inputs"]):
                label = ctk.CTkLabel(analog_wrap, text=f"Analog input IW{index}: --", text_color="black")
                label.pack(anchor="w", padx=12, pady=2)
                analog_inputs.append(label)

        input_labels = []
        marker_label = ctk.CTkLabel(board, text="Marker MK0: --", text_color="black")
        marker_label.pack(anchor="w", padx=16, pady=(8, 2))
        if counts["digital_inputs"]:
            input_wrap = ctk.CTkFrame(board, fg_color="#f7f7f7")
            input_wrap.pack(fill="x", pady=6, padx=8)
            ctk.CTkLabel(input_wrap, text="Digital inputs", text_color="black").pack(anchor="w", padx=8, pady=(8, 4))
            input_grid = ctk.CTkFrame(input_wrap, fg_color="transparent")
            input_grid.pack(fill="x", padx=8, pady=(0, 8))
            for index in range(counts["digital_inputs"]):
                label = ctk.CTkLabel(input_grid, text=f"I{index}: --", text_color="black")
                label.grid(row=index // 4, column=index % 4, padx=10, pady=4, sticky="w")
                input_labels.append(label)

        def read():
            snapshot = {"marker": client.read_area(Areas.MK, 0, 0, 1)}
            if counts["digital_outputs"]:
                byte_len = (counts["digital_outputs"] + 7) // 8
                snapshot["outputs"] = client.read_area(Areas.PA, 0, 0, byte_len)
            if counts["digital_inputs"]:
                byte_len = (counts["digital_inputs"] + 7) // 8
                snapshot["inputs"] = client.read_area(Areas.PE, 0, 0, byte_len)
            snapshot["analog_out"] = []
            for index in range(counts["analog_outputs"]):
                address = counts["output_address"] + (2 * index)
                raw = client.read_area(Areas.PA, 0, address, 2)
                snapshot["analog_out"].append((address, get_int(raw, 0)))
            snapshot["analog_in"] = []
            for index in range(counts["analog_inputs"]):
                address = counts["input_address"] + (2 * index)
                raw = client.read_area(Areas.PE, 0, address, 2)
                snapshot["analog_in"].append((address, get_int(raw, 0)))
            return snapshot

        def apply(snapshot, error):
            if error is not None:
                status.configure(text=f"Read error: {error}")
                return
            status.configure(text="Control panel is live.")
            marker = get_bool(snapshot["marker"], 0, 0)
            marker_label.configure(text=f"Marker MK0: {'ON' if marker else 'OFF'}")
            outputs = snapshot.get("outputs")
            if outputs is not None:
                for index, button in enumerate(output_buttons):
                    bit = get_bool(outputs, index // 8, index % 8)
                    button.configure(
                        text=f"Q{index}: {'ON' if bit else 'OFF'}",
                        fg_color=("green" if bit else "red"),
                    )
            inputs = snapshot.get("inputs")
            if inputs is not None:
                for index, label in enumerate(input_labels):
                    bit = get_bool(inputs, index // 8, index % 8)
                    label.configure(text=f"I{index}: {'ON' if bit else 'OFF'}")
            for label, (address, value) in zip(analog_outputs, snapshot["analog_out"]):
                voltage = (value / 27648.0) * 10.0
                label.configure(text=f"Analog output QW{address}: {value}    Voltage: {voltage:.2f} V")
            for label, (address, value) in zip(analog_inputs, snapshot["analog_in"]):
                label.configure(text=f"Analog input IW{address}: {value}")

        poll["state"] = start_poll(window, read, apply)
        status.configure(text="Reading the process image...")

    ctk.CTkButton(setup, text="Go", width=120, command=show_panel).grid(row=2, column=0, columnspan=2, pady=(0, 12), sticky="w", padx=8)
    show_panel()


def toggle_output(index, total_outputs):
    def work():
        byte_len = (total_outputs + 7) // 8
        data = bytearray(client.read_area(Areas.PA, 0, 0, byte_len))
        byte_index = index // 8
        bit_index = index % 8
        set_bool(data, byte_index, bit_index, not get_bool(data, byte_index, bit_index))
        client.write_area(Areas.PA, 0, 0, data)

    run_plc(
        main_window or connectapp,
        work,
        on_error=lambda err: messagebox.showerror("Write error", f"Failed to toggle Q{index}: {err}"),
    )


def open_data_block_window():
    window = make_toplevel("Data block", "760x680")
    ctk.CTkLabel(
        window,
        text="Choose a DB, start offset, and size. Sample values are in DB3: INT 42 at byte 2, DINT 1000 at byte 4, REAL 3.14 at byte 8.",
        text_color="black",
        wraplength=700,
        justify="left",
    ).pack(anchor="w", padx=20, pady=(16, 8))

    form = ctk.CTkFrame(window, fg_color="#f7f7f7")
    form.pack(fill="x", padx=20, pady=4)
    specs = [("db", "DB number", str(SAMPLE_DB)), ("offset", "Start offset", "0"), ("size", "Byte size", "16")]
    entries = {}
    for column, (key, label, preset) in enumerate(specs):
        ctk.CTkLabel(form, text=label, text_color="black").grid(row=0, column=column, padx=10, pady=(8, 0))
        entry = ctk.CTkEntry(form, width=140, justify="center")
        entry.insert(0, preset)
        entry.grid(row=1, column=column, padx=10, pady=(4, 12))
        entries[key] = entry
    ctk.CTkButton(form, text="Read", width=120, command=lambda: read_block()).grid(row=1, column=3, padx=10, pady=(16, 12))

    viewer = ctk.CTkTextbox(window, font=("Consolas", 13), wrap="none")
    viewer.pack(fill="both", expand=True, padx=20, pady=8)
    viewer.insert("end", "Press Read to load the data block.")
    viewer.configure(state="disabled")

    write_box = ctk.CTkFrame(window, fg_color="#f7f7f7")
    write_box.pack(fill="x", padx=20, pady=(0, 16))
    ctk.CTkLabel(write_box, text="Write", text_color="black").grid(row=0, column=0, padx=8, pady=(8, 0))
    ctk.CTkLabel(write_box, text="Offset", text_color="black").grid(row=0, column=1, padx=8, pady=(8, 0))
    ctk.CTkLabel(write_box, text="Type", text_color="black").grid(row=0, column=2, padx=8, pady=(8, 0))
    ctk.CTkLabel(write_box, text="Value", text_color="black").grid(row=0, column=3, padx=8, pady=(8, 0))
    ctk.CTkLabel(write_box, text="Bit", text_color="black").grid(row=0, column=4, padx=8, pady=(8, 0))
    write_offset = ctk.CTkEntry(write_box, width=90, placeholder_text="Same")
    write_offset.grid(row=1, column=1, padx=8, pady=(4, 12))
    write_type = ctk.CTkOptionMenu(write_box, values=["BOOL", "BYTE", "INT", "DINT", "REAL"], width=100)
    write_type.set("INT")
    write_type.grid(row=1, column=2, padx=8, pady=(4, 12))
    write_value = ctk.CTkEntry(write_box, width=140, placeholder_text="Value")
    write_value.grid(row=1, column=3, padx=8, pady=(4, 12))
    write_bit = ctk.CTkEntry(write_box, width=70, placeholder_text="0-7")
    write_bit.grid(row=1, column=4, padx=8, pady=(4, 12))
    ctk.CTkButton(write_box, text="Write", width=100, command=lambda: write_block()).grid(row=1, column=5, padx=8, pady=(4, 12))

    def show_text(text):
        viewer.configure(state="normal")
        viewer.delete("1.0", "end")
        viewer.insert("end", text)
        viewer.configure(state="disabled")

    def read_request():
        try:
            db_number = parse_int(entries["db"].get())
            offset = parse_int(entries["offset"].get())
            size = parse_int(entries["size"].get())
        except ValueError:
            messagebox.showerror("Error", "Enter the DB number, start offset, and byte size. None of these fields can be left empty.")
            return None
        if db_number < 0 or offset < 0:
            messagebox.showerror("Error", "DB number and start offset cannot be negative.")
            return None
        if not 1 <= size <= DB_SIZE:
            messagebox.showerror("Error", f"Byte size must be from 1 to {DB_SIZE}.")
            return None
        return db_number, offset, size

    def read_block():
        request = read_request()
        if request is None:
            return
        db_number, offset, size = request

        def work():
            return bytearray(client.read_area(Areas.DB, db_number, offset, size))

        def ok(data):
            show_text(f"DB{db_number}\n{describe_bytes(data, offset)}\n\n{format_dump(data, offset)}")

        run_plc(window, work, ok, lambda err: messagebox.showerror("Read error", f"Could not read DB{db_number}:\n{err}"))

    def write_block():
        request = read_request()
        if request is None:
            return
        db_number, start, _size = request
        try:
            offset = parse_int(write_offset.get(), default=start)
        except ValueError:
            messagebox.showerror("Error", "Write offset must be a whole number, or left blank to use the start offset.")
            return
        if offset < 0:
            messagebox.showerror("Error", "Write offset cannot be negative.")
            return
        raw = write_value.get().strip()
        if not raw:
            messagebox.showerror("Error", "Enter a value to write. The field cannot be left empty.")
            return
        kind = write_type.get()
        try:
            payload, bit = encode_value(kind, raw, write_bit.get())
        except ValueError as exc:
            messagebox.showerror("Error", str(exc))
            return

        def work():
            if kind == "BOOL":
                current = bytearray(client.db_read(db_number, offset, 1))
                set_bool(current, 0, bit, bool(payload))
                client.write_area(Areas.DB, db_number, offset, current)
            else:
                client.write_area(Areas.DB, db_number, offset, payload)

        def ok(_result):
            messagebox.showinfo("Success", f"Wrote {kind} to DB{db_number} at offset {offset}.")
            read_block()

        run_plc(window, work, ok, lambda err: messagebox.showerror("Write error", f"Could not write DB{db_number}:\n{err}"))

    read_block()


def whole_number(raw, label):
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{label} must be a whole number.") from exc


def encode_value(kind, raw, bit_text):
    if kind == "BOOL":
        if raw not in {"0", "1"}:
            raise ValueError("Enter 0 or 1 for a BOOL value.")
        try:
            bit = parse_int(bit_text, default=0)
        except ValueError as exc:
            raise ValueError("Bit must be a whole number from 0 to 7.") from exc
        if not 0 <= bit <= 7:
            raise ValueError("Bit must be from 0 to 7.")
        return int(raw), bit
    if kind == "BYTE":
        value = whole_number(raw, "A BYTE")
        if not 0 <= value <= 255:
            raise ValueError("A BYTE must be from 0 to 255.")
        return bytes([value]), 0
    if kind == "INT":
        value = whole_number(raw, "An INT")
        if not -32768 <= value <= 32767:
            raise ValueError("An INT must be from -32768 to 32767.")
        payload = bytearray(2)
        set_int(payload, 0, value)
        return payload, 0
    if kind == "DINT":
        value = whole_number(raw, "A DINT")
        if not -2147483648 <= value <= 2147483647:
            raise ValueError("A DINT must fit in a 32-bit integer.")
        payload = bytearray(4)
        set_dint(payload, 0, value)
        return payload, 0
    if kind == "REAL":
        try:
            number = float(raw)
        except ValueError as exc:
            raise ValueError("A REAL must be a number.") from exc
        payload = bytearray(4)
        set_real(payload, 0, number)
        return payload, 0
    raise ValueError("Choose a data type.")


def styled_button(parent, icon_path, text, command=None, packed=True, rely=None):
    icon = load_photo(icon_path, (30, 30))
    button = ctk.CTkButton(
        parent,
        image=icon,
        text=text,
        width=145,
        height=100,
        fg_color="#ffffff",
        hover_color="#ffffff",
        compound="top",
        anchor="center",
        corner_radius=5,
        font=("", 14),
        command=command,
        text_color="black",
    )
    if packed:
        button.pack(side="left", padx=12, pady=35)
    else:
        button.place(relx=0.80, rely=rely)

    def on_enter(_event):
        button.configure(fg_color="#1f1f1f", text_color="white")

    def on_leave(_event):
        button.configure(fg_color="#ffffff", text_color="black")

    button.bind("<Enter>", on_enter)
    button.bind("<Leave>", on_leave)
    button._icon = icon
    return button


def open_dashboard():
    global main_window
    if main_window is not None and main_window.winfo_exists():
        main_window.deiconify()
        connectapp.withdraw()
        return

    app = ctk.CTkToplevel(connectapp, fg_color="#ffffff")
    main_window = app
    app.title("Industrial Fault Management and Control Platform IFMCP")
    app.geometry("850x550")
    app.resizable(False, False)
    center_window(app)

    try:
        hero = load_photo("images/Gemini_Generated_Image_tnt61dtnt61dtnt6.png", (300, 300))
        hero_label = ctk.CTkLabel(app, image=hero, text="")
        hero_label.pack(pady=50, anchor="center")
        hero_label._image = hero
    except Exception:
        ctk.CTkLabel(app, text="IFMCP", text_color="black", font=("", 28)).pack(pady=80)

    connectapp.withdraw()

    def on_close():
        shutdown()
        app.destroy()
        connectapp.destroy()

    app.protocol("WM_DELETE_WINDOW", on_close)

    topbar = ctk.CTkFrame(app, height=250, corner_radius=0, fg_color="#ffffff")
    topbar.pack(side="bottom", fill="x")
    styled_button(topbar, "images/home.png", "Home")
    styled_button(topbar, "images/control-panel.png", "Control panel", command=open_control_panel)
    styled_button(topbar, "images/countdown.png", "Timer", command=open_timer_window)
    styled_button(topbar, "images/history.png", "Counter", command=open_counter_window)
    styled_button(topbar, "images/database.png", "Data Block", command=open_data_block_window)

    try:
        logo = load_photo("images/IFMCP.jpg", (200, 150))
        logo_label = ctk.CTkLabel(app, image=logo, text="")
        logo_label.place(x=10, y=10)
        logo_label._image = logo
    except Exception:
        pass

    styled_button(app, "images/setting.png", "Setting", packed=False, rely=0.05)
    styled_button(app, "images/smartphone.png", "Phone backup", packed=False, rely=0.25)
    styled_button(app, "images/global-network.png", "PLC Communication", packed=False, rely=0.45)


def connect_to_plc():
    global session_host
    host = ip_entry.get().strip()
    rack_text = rack_entry.get().strip()
    slot_text = slot_entry.get().strip()
    if not host or not rack_text or not slot_text:
        messagebox.showerror("Error", "Enter the IP address, slot, and rack. No field can be left empty.")
        return
    try:
        rack = int(rack_text)
        slot = int(slot_text)
    except ValueError:
        messagebox.showerror("Error", "Slot and rack must be whole numbers.")
        return
    connect_button.configure(state="disabled", text="Connecting...")

    def work():
        client.set_param(Parameter.PingTimeout, 2000)
        client.set_param(Parameter.RecvTimeout, 2000)
        if client.get_connected():
            client.disconnect()
        client.connect(host, rack, slot)
        if not client.get_connected():
            raise RuntimeError("The PLC did not accept the connection.")
        try:
            cpu_state = client.get_cpu_state()
        except Exception:
            cpu_state = "Unknown"
        return cpu_state

    def ok(cpu_state):
        global session_host
        session_host = host
        connect_button.configure(state="normal", text="Connect")
        messagebox.showinfo("Success", f"Connected to the PLC at {host}.\nCPU status: {cpu_state}")
        open_dashboard()

    def fail(err):
        connect_button.configure(state="normal", text="Connect")
        messagebox.showerror("Error", f"Could not connect to the PLC:\n{err}")

    run_plc(connectapp, work, ok, fail)


def start_virtual_plc():
    if virtual_button.cget("state") == "disabled":
        return
    virtual_button.configure(state="disabled", text="Starting...")
    virtual_status.configure(text="Starting the virtual PLC...")

    def work():
        virtual_plc.start()

    def ok(_result):
        virtual_button.configure(state="normal", text="Virtual PLC running")
        virtual_status.configure(
            text=f"Virtual PLC is listening on {VIRTUAL_HOST}:{VIRTUAL_PORT}. DB0-DB10, MK, PA, and PE are ready."
        )
        ip_entry.delete(0, "end")
        ip_entry.insert(0, VIRTUAL_HOST)
        rack_entry.delete(0, "end")
        rack_entry.insert(0, str(VIRTUAL_RACK))
        slot_entry.delete(0, "end")
        slot_entry.insert(0, str(VIRTUAL_SLOT))
        if auto_connect.get():
            connect_to_plc()

    def fail(err):
        virtual_button.configure(state="normal", text="Start Virtual PLC")
        virtual_status.configure(text="The virtual PLC did not start.")
        messagebox.showerror(
            "Virtual PLC",
            f"Could not start the virtual PLC on port {VIRTUAL_PORT}.\n"
            f"Close any program already using that port and try again.\n\n{err}",
        )

    run_plc(connectapp, work, ok, fail)


def build_login():
    global ip_entry, rack_entry, slot_entry, connect_button, virtual_button, virtual_status, auto_connect
    connectapp = ctk.CTk(fg_color="#ffffff")
    connectapp.title("Connect to PLC")
    connectapp.geometry("440x620")
    connectapp.resizable(False, False)
    set_icon(connectapp)

    try:
        welcome = load_photo("images/welcomelogin.png", (250, 100))
        welcome_label = ctk.CTkLabel(connectapp, image=welcome, text="")
        welcome_label.pack(pady=(24, 8))
        welcome_label._image = welcome
    except Exception:
        ctk.CTkLabel(connectapp, text="Connect to PLC", text_color="black", font=("", 22)).pack(pady=24)

    frame = ctk.CTkFrame(connectapp, width=360, corner_radius=15)
    frame.pack(padx=30, pady=10, fill="x")

    ctk.CTkLabel(frame, text="IP address", text_color="black").grid(row=0, column=0, padx=16, pady=(20, 6), sticky="w")
    ip_entry = ctk.CTkEntry(frame, width=180, placeholder_text="IP address")
    ip_entry.grid(row=0, column=1, padx=16, pady=(20, 6))

    ctk.CTkLabel(frame, text="Slot", text_color="black").grid(row=1, column=0, padx=16, pady=6, sticky="w")
    slot_entry = ctk.CTkEntry(frame, width=180, placeholder_text="Slot")
    slot_entry.grid(row=1, column=1, padx=16, pady=6)

    ctk.CTkLabel(frame, text="Rack", text_color="black").grid(row=2, column=0, padx=16, pady=6, sticky="w")
    rack_entry = ctk.CTkEntry(frame, width=180, placeholder_text="Rack")
    rack_entry.grid(row=2, column=1, padx=16, pady=6)

    connect_button = ctk.CTkButton(frame, text="Connect", command=connect_to_plc)
    connect_button.grid(row=3, column=0, columnspan=2, pady=(16, 8))

    virtual_button = ctk.CTkButton(frame, text="Start Virtual PLC", command=start_virtual_plc)
    virtual_button.grid(row=4, column=0, columnspan=2, pady=8)

    auto_connect = BooleanVar(value=True)
    ctk.CTkCheckBox(
        frame,
        text="Connect automatically",
        variable=auto_connect,
        text_color="black",
    ).grid(row=5, column=0, columnspan=2, pady=(4, 8))

    virtual_status = ctk.CTkLabel(
        frame,
        text="Start the virtual PLC to test DB, timer, counter, and I/O without another terminal.",
        text_color="black",
        wraplength=320,
        justify="left",
    )
    virtual_status.grid(row=6, column=0, columnspan=2, padx=16, pady=(4, 18))

    def on_close():
        shutdown()
        connectapp.destroy()

    connectapp.protocol("WM_DELETE_WINDOW", on_close)
    center_window(connectapp)
    return connectapp


def main():
    global connectapp
    ctk.set_appearance_mode("light")
    connectapp = build_login()
    connectapp.mainloop()


if __name__ == "__main__":
    main()
