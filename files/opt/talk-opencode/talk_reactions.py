import threading

# STATUS_REACTIONS_V1: service emojis (gear/sad/check/cross). True restores them.
STATUS_REACTIONS = False
STATUS_EMOJI = ("⚙️", "😢", "✅", "❌")

class Progress:
    def __init__(self, send, message_id, previous=None):
        self.callback = getattr(send, "react", None)
        self.message_id = str(message_id or "")
        self.current = list(previous) if isinstance(previous, tuple) else ([previous] if previous else [])
        self.lock = threading.Lock()
        self.closed = False
        self.timer = None

    def change(self, emoji):
        with self.lock:
            if self.closed or not self.callback or not self.message_id:
                return
            try:
                if not STATUS_REACTIONS and emoji in STATUS_EMOJI:
                    for previous in [e for e in self.current if e in STATUS_EMOJI]:
                        if not self.callback("DELETE", self.message_id, previous):
                            return
                        self.current.remove(previous)
                    return
                if self.current == [emoji]:
                    return
                for previous in list(self.current):
                    if not self.callback("DELETE", self.message_id, previous):
                        return
                    self.current.remove(previous)
                if self.callback("POST", self.message_id, emoji):
                    self.current = [emoji]
            except Exception as error:
                print("Reaction:", type(error).__name__, flush=True)

    def add(self, emoji):  # USAGE_LEVEL_V1
        with self.lock:
            if self.closed or not self.callback or not self.message_id:
                return
            try:
                if emoji in self.current:
                    return
                if self.callback("POST", self.message_id, emoji):
                    self.current.append(emoji)
            except Exception as error:
                print("Reaction:", type(error).__name__, flush=True)

    def start(self):
        self.change("⚙️")
        self.timer = threading.Timer(30, self.change, args=("😢",))
        self.timer.daemon = True
        self.timer.start()

    def finish(self, success):
        self.close_timer()
        self.change("✅" if success else "❌")

    def close_timer(self):
        if self.timer:
            self.timer.cancel()

    def close(self):
        self.close_timer()
        with self.lock:
            self.closed = True
