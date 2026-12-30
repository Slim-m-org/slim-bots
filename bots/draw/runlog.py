"""One log line per command outcome, with stage timings; never a secret and never the words a member typed."""

import json
import logging
import time
from contextlib import contextmanager

logger = logging.getLogger("draw")


class RunLog:
    def __init__(self, command, channel_id, clock=time.monotonic):
        self.command, self.channel_id, self.clock = command, channel_id, clock
        self.source, self.stages, self.started, self.finished, self.notes, self.extra = None, {}, clock(), False, [], {}

    @contextmanager
    def stage(self, name):
        """Adds the time spent inside the block to the stage `name`, even when it raises."""
        begin = self.clock()
        try:
            yield
        finally:
            self.stages[name] = self.stages.get(name, 0.0) + (self.clock() - begin)

    def set(self, key, value):
        """A named fact for the line, such as how the picture was cropped."""
        self.extra[key] = " ".join(str(value).split())[:60]

    def note(self, text):
        """A short reason worth keeping in the line, such as why a picture source was passed over."""
        self.notes.append(" ".join(str(text).split())[:100])

    def done(self, outcome):
        """Writes the one line for this command; later calls do nothing."""
        if self.finished:
            return
        self.finished = True
        fields = [f"command={self.command}", f"channel={self.channel_id}", f"outcome={json.dumps(str(outcome)[:120])}"]
        if self.source:
            fields.append(f"source={self.source}")
        fields += [f"{key}={json.dumps(value)}" if " " in value else f"{key}={value}" for key, value in self.extra.items()]
        fields += [f"{name}={seconds:.1f}s" for name, seconds in self.stages.items()]
        fields.append(f"total={self.clock() - self.started:.1f}s")
        if self.notes:
            fields.append(f"notes={json.dumps('; '.join(self.notes[:6]))}")
        logger.info("%s", " ".join(fields))

    def failed(self, err):
        """Records an unexpected exception: its class as the outcome after a line with its traceback."""
        logger.error("unexpected error in `%s`", self.command, exc_info=err)
        self.done(f"error {type(err).__name__}")
