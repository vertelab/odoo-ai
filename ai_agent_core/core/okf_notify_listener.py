# -*- coding: utf-8 -*-
"""Lyssnaren för OKF NOTIFY-triggern.

Triggern `okf_dirty_notify` (i `ai_okf_mixin._auto_init`) skickar
`pg_notify('okf_dirty', '<tabell>:<id>')` när en post får
`okf_dirty = True`. Den här modulen lyssnar på kanalen och indexerar
posten direkt — i stället för att vänta på nästa cron-varv.

MÖNSTRET är `queue_job` (OCA): en egen tråd med en egen DB-anslutning
som gör `LISTEN queue_job` (jobrunner/runner.py:266). Vi kopierar formen,
inte koden.

VARFÖR EGEN ANSLUTNING: en `LISTEN`-anslutning kan inte dela transaktion
med Odoo:s arbetsanslutning. Lyssnar-anslutningen är läs-only (bara
`LISTEN` + `poll()`); indexeringen görs i en vanlig Odoo-cursor.

DEBOUNCE: en burst av 50 dirty-poster ger 50 notiser. Lyssnaren samlar
ihop dem i ett fönster (1 s) och indexerar i en batch — samma
`batch_size` som cronen.

KRASCH → cronen (1 h) tar över. Ingen retry-loop som snurrar: tråden
loggar och avslutas, cronen är uppsamlingsskyddet.
"""

import logging
import select
import threading

_logger = logging.getLogger(__name__)

#: Hur länge lyssnaren samlar notiser innan den indexerar (sekunder).
#: En burst av 50 poster ger 50 notiser — de ska bli en batch, inte 50.
DEBOUNCE_SECONDS = 1.0

#: Hur ofta lyssnaren vaknar och kollar om tråden ska avslutas (sekunder).
POLL_TIMEOUT = 1.0

#: Kanalnamnet — samma som `ai.okf.mixin.OKF_NOTIFY_CHANNEL`.
CHANNEL = 'okf_dirty'


class OkfNotifyListener:
    """En tråd som lyssnar på `okf_dirty` och väcker indexeraren."""

    def __init__(self, dbname):
        self.dbname = dbname
        self._stop = threading.Event()
        self._thread = None
        self._conn = None

    # -- livscykel -----------------------------------------------------

    def start(self):
        """Starta tråden (idempotent: en tråd per databas)."""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name='okf-notify-listener', daemon=True)
        self._thread.start()
        _logger.info('OKF notify listener started for %s', self.dbname)

    def stop(self):
        """Stoppa tråden rent (sätt flaggan och väck select())."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        _logger.info('OKF notify listener stopped for %s', self.dbname)

    # -- lyssnandet ----------------------------------------------------

    def _connect(self):
        """En egen psycopg2-anslutning till samma databas."""
        import psycopg2
        from odoo.sql_db import connection_info_for
        # `connection_info_for` returnerar (dbname, connection_params) —
        # inte en dict.
        _dbname, info = connection_info_for(self.dbname)
        conn = psycopg2.connect(**info)
        conn.set_isolation_level(
            psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
        with conn.cursor() as cr:
            cr.execute('LISTEN %s' % CHANNEL)
        return conn

    def _run(self):
        """Huvudloopen: LISTEN → poll → debounce → indexera."""
        try:
            self._conn = self._connect()
        except Exception:  # noqa: BLE001 — cronen tar över
            _logger.exception(
                'OKF notify listener could not connect for %s — the '
                'hourly cron is the safety net', self.dbname)
            return

        pending = []
        while not self._stop.is_set():
            try:
                # Vänta på en notis (eller timeout så vi kan avsluta).
                ready, _, _ = select.select(
                    [self._conn], [], [], POLL_TIMEOUT)
                if ready:
                    self._conn.poll()
                    while self._conn.notifies:
                        note = self._conn.notifies.pop(0)
                        pending.append(note.payload)
            except Exception:  # noqa: BLE001 — krasch → cronen tar över
                _logger.exception(
                    'OKF notify listener poll failed for %s — stopping; '
                    'the hourly cron is the safety net', self.dbname)
                break

            if pending:
                # Debounce: samla i ett fönster så en burst blir en batch.
                self._stop.wait(DEBOUNCE_SECONDS)
                batch, pending = pending, []
                _logger.debug('OKF notify: %d notification(s) -> %s',
                              len(batch), batch[:5])
                self._index_batch(batch)

        try:
            if self._conn:
                self._conn.close()
        except Exception:  # noqa: BLE001
            pass

    # -- indexeringen --------------------------------------------------

    @staticmethod
    def _parse_payloads(payloads):
        """`<tabell>:<id>` → ordnad lista av (modell, id), dubbletter bort.

        Ren funktion (ingen DB) så den kan testas utan anslutning.
        """
        seen = set()
        out = []
        for payload in payloads:
            if ':' not in (payload or ''):
                continue
            model_name, _sep, res_id = payload.partition(':')
            try:
                res_id = int(res_id)
            except (TypeError, ValueError):
                continue
            key = (model_name, res_id)
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
        return out

    def _index_batch(self, payloads):
        """Indexera en batch av `<tabell>:<id>`-payloads.

        En egen cursor (inte lyssnar-anslutningen) — samma väg som cronen:
        `_okf_index_record()`. En savepoint per post så en post som kastar
        inte förgiftar resten.
        """
        from odoo.api import Environment, SUPERUSER_ID
        from odoo.modules.registry import Registry

        seen = self._parse_payloads(payloads)
        if not seen:
            return
        _logger.debug('OKF notify: indexing %d record(s): %s',
                      len(seen), seen[:5])

        try:
            registry = Registry(self.dbname)
            with registry.cursor() as cr:
                env = Environment(cr, SUPERUSER_ID, {})
                # Triggern skickar TG_TABLE_NAME (tabellnamnet, 'res_partner')
                # — `env[...]` vill ha modellnamnet ('res.partner').
                # `ir.model` har inget `table`-fält i Odoo 18, så vi bygger
                # kartan ur registret: modell → `_table`.
                table_to_model = {
                    Model._table: name
                    for name, Model in env.registry.models.items()
                    if getattr(Model, '_table', None)
                }
                for table_name, res_id in seen:
                    model_name = table_to_model.get(table_name)
                    if not model_name or model_name not in env:
                        continue
                    try:
                        with env.cr.savepoint():
                            # En worker per post: alla workers lyssnar på
                            # samma kanal och får samma notis. En advisory
                            # lock (per post) gör att bara en indexerar —
                            # de andra hoppar över (lock_timeout).
                            env.cr.execute(
                                'SET LOCAL lock_timeout = 200')
                            env.cr.execute(
                                'SELECT pg_try_advisory_xact_lock('
                                'hashtext(%s))',
                                ('okf_notify:%s:%s' % (
                                    table_name, res_id),))
                            if not env.cr.fetchone()[0]:
                                continue
                            rec = env[model_name].sudo().browse(res_id)
                            if not rec.exists():
                                continue
                            if not rec.okf_dirty:
                                continue
                            rec._okf_index_record()
                    except Exception:  # noqa: BLE001 — cronen tar över
                        _logger.warning(
                            'OKF notify: indexing failed for %s,%s',
                            model_name, res_id, exc_info=True)
                env.cr.commit()
        except Exception:  # noqa: BLE001 — cronen tar över
            _logger.exception(
                'OKF notify: batch indexing failed — the hourly cron '
                'is the safety net')


#: En lyssnare per databas (modulnivå — överlever modulomladdning).
_LISTENERS = {}


def start_listener(dbname):
    """Starta lyssnaren för en databas (idempotent)."""
    listener = _LISTENERS.get(dbname)
    if listener is None:
        listener = OkfNotifyListener(dbname)
        _LISTENERS[dbname] = listener
    listener.start()
    return listener


def stop_listener(dbname):
    """Stoppa lyssnaren för en databas."""
    listener = _LISTENERS.pop(dbname, None)
    if listener:
        listener.stop()
