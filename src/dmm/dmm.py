import os
import argparse
import logging
import threading

import multiprocessing
import uvicorn

from dmm.core.config import config_get, config_get_int
from dmm.core.rucio import RucioConnection
from dmm import follow_log_file_in_child
from dmm.db.session import get_engine
from dmm.core.health import reset_heartbeats
from dmm.core.fts import check_fts_config, stream_adjustment_enabled
from dmm.api.frontend import auth_enabled
from dmm.api.auth import login_settings

from dmm.daemons.core.sites import RefreshSiteDBDaemon, EndpointLivenessDaemon

from dmm.daemons.rucio.initializer import RucioInitDaemon
from dmm.daemons.rucio.modifier import RucioModifierDaemon
from dmm.daemons.rucio.finisher import RucioFinisherDaemon
from dmm.daemons.rucio.heartbeat import RucioHeartbeatDaemon

from dmm.daemons.fts.modifier import FTSModifierDaemon
from dmm.daemons.fts.monitor import FTSMonitorDaemon

from dmm.daemons.sense.handler import SENSEHandlerDaemon
from dmm.daemons.sense.stager import SENSEStagerDaemon
from dmm.daemons.sense.provisioner import SENSEProvisionerDaemon
from dmm.daemons.sense.modifier import SENSEModifierDaemon
from dmm.daemons.sense.canceller import SENSECancellerDaemon
from dmm.daemons.sense.deleter import SENSEDeleterDaemon

from dmm.daemons.core.allocator import AllocatorDaemon
from dmm.daemons.core.decider import DeciderDaemon
from dmm.daemons.core.monit import MonitDaemon

from dmm.api.frontend import api

class DMM:
    def __init__(self) -> None:
        logging.getLogger().setLevel(config_get("dmm", "log_level", default="INFO").upper())

        self.port = config_get_int("dmm", "port")

        # frequencies at which daemons run (in seconds)
        self.rucio_frequency = config_get_int("daemons", "rucio", default=60, constraint="nonneg")
        self.dmm_frequency = config_get_int("daemons", "dmm", default=60, constraint="nonneg")
        self.sense_frequency = config_get_int("daemons", "sense", default=60, constraint="nonneg")
        self.monit_frequency = config_get_int("daemons", "monit", default=60, constraint="nonneg")
        self.sites_frequency = config_get_int("daemons", "db", default=7200, constraint="nonneg")
        self.liveness_frequency = config_get_int("daemons", "liveness", default=60)
        self.fts_frequency = config_get_int("daemons", "fts", default=60)
        # Not optional: daemons that need Rucio wait on its answer, and with
        # nothing asking they would wait forever after one failed check.
        self.rucio_heartbeat_frequency = config_get_int("daemons", "rucio_heartbeat", default=60, constraint="pos")

        if stream_adjustment_enabled():
            check_fts_config()

        self.lock = threading.Lock()
        self.running = True
        self.threads = []

        # Connects on first use, so DMM starts whether or not Rucio is up.
        self.rucio_client = RucioConnection(
            probe_timeout=config_get_int("rucio", "heartbeat_timeout", default=30, constraint="pos"),
        )
    
    @staticmethod
    def run_server(port):
        follow_log_file_in_child()
        get_engine().dispose(close=False)
        try:
            uvicorn.run(api, host="0.0.0.0", port=port)
        except BaseException:
            if port == 31601:
                raise
            logging.error(f"Failed to start frontend on {port}, trying default port 31601", exc_info=True)
            uvicorn.run(api, host="0.0.0.0", port=31601)

    def start(self) -> None:
        logging.info("Starting Daemons")

        # Heartbeats from a previous run would otherwise keep a renamed or
        # removed daemon permanently red.
        reset_heartbeats()

        login_settings()
        if not auth_enabled():
            logging.warning(
                "Neither [auth] login nor [dmm] api_token is set: mark_finished, "
                "update_fts_limit, reinitialize_sense, reinitialize_request and "
                "refresh_sites accept unauthenticated POSTs from anyone who can "
                "reach this service"
            )

        # Fork the frontend while this process is still single-threaded. A fork
        # copies every lock as it stands but only the forking thread, so a lock
        # some daemon thread held at that instant stays held in the child with
        # no one to release it, and the frontend hangs before it ever binds
        # its port. The pod still looks healthy; the ingress answers 503.
        frontend_process = multiprocessing.Process(target=self.run_server, args=(self.port,), name="Frontend")
        frontend_process.start()
        
        logging.info("Initializing site database - this must complete before other daemons start")
        sitedb = RefreshSiteDBDaemon(frequency=self.sites_frequency, kwargs={"client": self.rucio_client})
        if not self.rucio_client.check():
            logging.warning("Starting without Rucio; the site database is initialized once it answers")
        else:
            try:
                sitedb.run_once(client=self.rucio_client, session=None)
                logging.info("Site database initialization completed successfully")
            except Exception as e:
                logging.error(f"Failed to initialize site database: {e}", exc_info=True)
                logging.warning("Continuing with daemon startup, but some daemons may fail without site data")

        rucio_heartbeat = RucioHeartbeatDaemon(frequency=self.rucio_heartbeat_frequency, kwargs={"client": self.rucio_client})
        thread = rucio_heartbeat.start(threading.Lock())
        if thread:
            self.threads.append(thread)

        allocator = AllocatorDaemon(frequency=self.dmm_frequency)
        decider = DeciderDaemon(frequency=self.dmm_frequency)
        liveness = EndpointLivenessDaemon(frequency=self.liveness_frequency)

        monit = MonitDaemon(frequency=self.monit_frequency)
        fts_monit = FTSMonitorDaemon(frequency=self.monit_frequency, kwargs={"client": self.rucio_client})
        
        rucio_init = RucioInitDaemon(frequency=self.rucio_frequency, kwargs={"client": self.rucio_client})
        rucio_modifier = RucioModifierDaemon(frequency=self.rucio_frequency, kwargs={"client": self.rucio_client})
        rucio_finisher = RucioFinisherDaemon(frequency=self.rucio_frequency, kwargs={"client": self.rucio_client})
        
        sense_updater = SENSEHandlerDaemon(frequency=self.sense_frequency)
        stager = SENSEStagerDaemon(frequency=self.sense_frequency)
        provision = SENSEProvisionerDaemon(frequency=self.sense_frequency)
        sense_modifier = SENSEModifierDaemon(frequency=self.sense_frequency)
        canceller = SENSECancellerDaemon(frequency=self.sense_frequency)
        deleter = SENSEDeleterDaemon(frequency=self.sense_frequency)

        daemons = [
            sitedb, liveness, allocator, decider, monit, fts_monit,
            rucio_init, rucio_modifier, rucio_finisher,
            sense_updater, stager, provision, sense_modifier,
            canceller, deleter
        ]
        if stream_adjustment_enabled():
            daemons.append(FTSModifierDaemon(frequency=self.fts_frequency))
        else:
            logging.info("FTS stream adjustment is off ([fts] enabled=false): FTS's optimizer sets the streams")

        intake = () if config_get("db", "db_type", default="postgresql") == "sqlite" else (rucio_init, allocator, liveness)

        logging.info("Starting all daemon threads")
        for daemon in daemons:
            thread = daemon.start(threading.Lock() if daemon in intake else self.lock)
            if thread:
                self.threads.append(thread)

        logging.info("All daemons and frontend started successfully")

    def stop(self) -> None:
        logging.info("Stopping DMM and all daemons")
        self.running = False
        
        for thread in self.threads:
            if thread.is_alive():
                thread.join(timeout=10)
        
        logging.info("DMM stopped successfully")

def main():
    argparser = argparse.ArgumentParser()
    argparser.add_argument("--config", help="Path to the configuration file")

    args = argparser.parse_args()

    if args.config:
        os.environ["DMM_CONFIG"] = args.config

    logging.info("Starting DMM")
    dmm = DMM()
    dmm.start()
        

if __name__ == "__main__":
    main()