import asyncio
import json
import logging
import threading
import time

from app.config import config
from binance import ThreadedWebsocketManager
from binance import Client
import app.db.timescaledb.crud as q
from app.ingest import historical_data_to_db as h
from app.config.config import STREAM_MARKET_DATA_KAFKA, KAFKA_MARKET_DATA_TOPIC
from app.kafka.kafka_utils import get_kafka_producer_or_none
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

api_key = config.API_KEY
api_secret = config.API_SECRET

# Kline updates arrive every few seconds, so a silent socket is a dead socket
NO_MESSAGE_TIMEOUT_S = 120
# A closed 1m candle should be stored every minute
NO_CANDLE_TIMEOUT_S = 180
CHECK_EVERY_S = 5
CONNECT_TIMEOUT_S = 30
SETTLE_S = 5
RETRY_MIN_S = 5
RETRY_MAX_S = 60
BACKFILL_RETRY_S = 60


class StreamStatus:
    """What the live stream last did; read by /health."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started_at = None
        self.last_message_at = None
        self.last_stored_at = None
        self.restarts = 0
        self.pending_backfill = 0

    def snapshot(self):
        now = self.clock()

        def age(t):
            return None if t is None else int(now - t)

        if self.started_at is None:
            state = "not_started"
        elif self.last_stored_at is None:
            state = "starting" if now - self.started_at < NO_CANDLE_TIMEOUT_S else "unhealthy"
        elif now - self.last_stored_at >= NO_CANDLE_TIMEOUT_S:
            state = "unhealthy"
        elif self.pending_backfill:
            state = "backfilling"
        else:
            state = "healthy"
        return {
            "status": state,
            "seconds_since_message": age(self.last_message_at),
            "seconds_since_stored_candle": age(self.last_stored_at),
            "restarts": self.restarts,
            "symbols_awaiting_backfill": self.pending_backfill,
        }


stream_status = StreamStatus()


class StreamKLineData:
    ''' Refactor later to handle multiple sources of streams
     and to cater to multiple symbols in a distributed env'''

    def __init__(self, session, backfill_session=None, manager_factory=None, downloader_factory=None,
                 status=stream_status, clock=time.monotonic):
        self.session = session  # used only by the socket thread
        # backfill runs while the socket is live, so it needs its own session
        self.backfill_session = backfill_session or Session(bind=session.bind, future=True)
        self.manager_factory = manager_factory or (lambda: ThreadedWebsocketManager(api_key=api_key, api_secret=api_secret))
        self.downloader_factory = downloader_factory or (lambda: h.BinanceDownloader(self.backfill_session))
        self.status = status
        self.clock = clock
        self.kline = Client.KLINE_INTERVAL_1MINUTE
        self.symbols = q.get_active_symbols(self.session, True)
        self.stream = []
        self.kafka_producer = get_kafka_producer_or_none() if STREAM_MARKET_DATA_KAFKA else None
        self.pending_backfill = {}  # symbol -> epoch seconds to fetch from
        self.last_message_at = None
        self._stop = threading.Event()
        self.build_stream_names()

    def build_stream_names(self):
        # other streams: https://binance-docs.github.io/apidocs/futures/en/#individual-symbol-mini-ticker-stream
        for symbol in self.symbols:
            self.stream.append(symbol.lower() + '@kline_' + Client.KLINE_INTERVAL_1MINUTE)
        print(str(self.stream) + " Subscribed")
        return self.stream

    def main(self):
        """Keep the stream running: restart it when it fails or goes silent."""
        self.status.started_at = self.clock()
        delay = RETRY_MIN_S
        while not self._stop.is_set():
            began = self.clock()
            try:
                self.run_session()
            except Exception:
                logger.exception("Binance kline stream session failed")
            if self._stop.is_set():
                break
            self.status.restarts += 1
            delay = RETRY_MIN_S if self.clock() - began > 300 else min(delay * 2, RETRY_MAX_S)
            logger.warning("Restarting Binance kline stream in %s s", delay)
            self._stop.wait(delay)

    def stop(self):
        self._stop.set()

    def run_session(self):
        """One websocket connection, plus a backfill of whatever was missed before it."""
        # read the resume points before the socket stores anything newer
        self.remember_backfill_starts()
        failed = threading.Event()
        manager = self.start_socket(failed)
        try:
            self._stop.wait(SETTLE_S)
            self.backfill()
            next_backfill = self.clock() + BACKFILL_RETRY_S
            while not self._stop.wait(CHECK_EVERY_S):
                if failed.is_set() or not manager.is_alive():
                    logger.error("Binance websocket failed")
                    return
                if self.clock() - self.last_message_at > NO_MESSAGE_TIMEOUT_S:
                    logger.error("No Binance kline message for %s s", NO_MESSAGE_TIMEOUT_S)
                    return
                if self.pending_backfill and self.clock() >= next_backfill:
                    self.backfill()
                    next_backfill = self.clock() + BACKFILL_RETRY_S
        finally:
            failed.set()  # ignore anything the old socket still delivers
            self.stop_socket(manager)

    def remember_backfill_starts(self):
        for symbol in self.symbols:
            table = q.create_table_if_not_exists(symbol, self.kline, self.backfill_session)
            last = q.get_last_close_time(table, self.backfill_session)
            start = last.timestamp() if last is not None else config.START_OF_TIME
            # an unfinished earlier backfill keeps its older start
            self.pending_backfill.setdefault(symbol, start)
        self.status.pending_backfill = len(self.pending_backfill)

    def backfill(self):
        for symbol, start in list(self.pending_backfill.items()):
            try:
                self.downloader_factory().fetch_since(symbol, start)
                del self.pending_backfill[symbol]
            except Exception:
                logger.exception("Backfill failed for %s; will retry", symbol)
            self.status.pending_backfill = len(self.pending_backfill)

    def start_socket(self, failed):
        # each manager gets a fresh event loop; the previous one may be unusable
        asyncio.set_event_loop(asyncio.new_event_loop())
        manager = self.manager_factory()
        manager.daemon = True
        manager.start()
        try:
            # the library waits forever for its socket manager if the first connection fails
            deadline = self.clock() + CONNECT_TIMEOUT_S
            while getattr(manager, "_bsm", None) is None:
                if not manager.is_alive() or self.clock() > deadline:
                    raise ConnectionError("Could not connect to Binance")
                time.sleep(0.1)
            self.last_message_at = self.clock()
            manager.start_multiplex_socket(callback=lambda msg: self.handle_message(msg, failed),
                                           streams=self.stream)
        except Exception:
            self.stop_socket(manager)
            raise
        return manager

    def stop_socket(self, manager):
        try:
            manager.stop()
            manager.join(10)
            if manager.is_alive():
                # a listener that died never removes itself, which blocks the manager thread
                getattr(manager, "_socket_running", {}).clear()
                manager.join(5)
        except Exception:
            logger.exception("Error stopping Binance websocket")

    def handle_message(self, msg, failed):
        # never raise: an exception here kills the library's listener
        try:
            if failed.is_set():
                return
            if 'data' not in msg:
                if msg.get('e') == 'error':
                    logger.error("Binance websocket error: %s", msg.get('m'))
                    failed.set()
                return
            data = msg['data']
            if data.get('e') != 'kline':
                return
            self.last_message_at = self.status.last_message_at = self.clock()
            symbol, candle_stick = convert_to_candle_stick(data)
            # store a candle only once it has closed; earlier updates are incomplete
            if data['k']['x']:
                if q.insert_kline_rows(symbol, self.kline, candle_stick, self.session):
                    self.status.last_stored_at = self.clock()
            if STREAM_MARKET_DATA_KAFKA and self.kafka_producer:
                self.kafka_producer.send(KAFKA_MARKET_DATA_TOPIC, json.dumps(candle_stick).encode('utf-8'))
        except Exception:
            logger.exception("Error handling Binance kline message")

    #https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md


def convert_to_candle_stick(msg):
    symbol = msg['s']
    # normalise as per csv kline
    candle_stick = [[msg['k']['t'], msg['k']['o'], msg['k']['h'], msg['k']['l'], msg['k']['c'], msg['k']['v'], msg['k']['T'], msg['k']['q'], msg['k']['n'], msg['k']['V'], msg['k']['Q'], msg['k']['B']]]
    return symbol, candle_stick
