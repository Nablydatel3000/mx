"""systemd owns the independent timer; pings require progress of trading thread."""
import os
import socket
import threading
import time

from .models import DataError


class ProgressWatchdog:
    def __init__(self,*,monotonic=time.monotonic,notify=None):
        self.monotonic=monotonic;self.last=monotonic();self.notify=notify or self.send
        self.stop_event=threading.Event();self.thread=None;self.last_sent=None

    def pulse(self):self.last=self.monotonic()

    def send(self,message):
        address=os.environ.get('NOTIFY_SOCKET','')
        if not address or len(address)>107:raise DataError('systemd notification socket required')
        if address.startswith('@'):address='\0'+address[1:]
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
            sock.settimeout(.2);sock.sendto(message.encode('ascii'),address)

    def tick(self):
        age=self.monotonic()-self.last
        if not 0<=age<=120 or self.last==self.last_sent:return False
        try:
            self.notify('WATCHDOG=1');self.last_sent=self.last;return True
        except OSError:return False  # No detached helper may authorize trading.

    def start(self):
        if os.environ.get('WATCHDOG_USEC')!='180000000':raise DataError('Expected systemd WatchdogSec=180s')
        self.notify('READY=1\nSTATUS=Local state verified; broker reconciliation required')
        def watch():
            while not self.stop_event.wait(10):self.tick()
        self.thread=threading.Thread(target=watch,name='live-progress-watchdog',daemon=True);self.thread.start()
        return self

    def close(self):
        self.stop_event.set()
        if self.thread:self.thread.join(timeout=1)
        try:self.notify('STOPPING=1')
        except OSError:pass
