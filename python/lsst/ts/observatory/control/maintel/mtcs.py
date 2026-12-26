# This file is part of ts_observatory_control.
#
# Developed for the Vera C. Rubin Observatory Telescope and Site Systems.
# This product includes software developed by the LSST Project
# (https://www.lsst.org).
# See the COPYRIGHT file at the top-level directory of this distribution
# for details of code ownership.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

__all__ = ["MTCS"]

import asyncio
import contextlib
import copy
import enum
import logging
import time
import types
import typing

import astropy.units as u
import numpy as np
from astropy.coordinates import Angle
from lsst.ts import salobj, utils
from lsst.ts.utils import angle_diff
from lsst.ts.xml.enums import (
    MTAOS,
    MTM1M3,
    MTM2,
    MTDome,
    MTDomeTrajectory,
    MTMount,
    MTPtg,
    MTRotator,
)
from lsst.ts.xml.tables.m1m3 import FATable, ForceActuatorData, force_actuator_from_id

from ..base_tcs import BaseTCS
from ..constants import mtcs_constants
from ..remote_group import Usages, UsagesResources


class MTCSUsages(Usages):
    """MTCS usages definition.

    Notes
    -----

    Additional usages definition:

    * Slew: Enable all slew operations.
    * StartUp: Enable startup operations.
    * Shutdown: Enable shutdown operations.
    * PrepareForFlatfield: Enable preparation for flat-field.
    * DryTest: Don't add any remote.
    * PrepareForVent: Enable the Simonyi evening venting protocol
      (dome/louver/shutter positioning, mirror cover, pointing).
    """

    Slew = 1 << 3
    StartUp = 1 << 4
    Shutdown = 1 << 5
    PrepareForFlatfield = 1 << 6
    DryTest = 1 << 7
    AOS = 1 << 8
    PrepareForVent = 1 << 9

    def __iter__(self) -> typing.Iterator[int]:
        return iter(
            [
                self.All,
                self.StateTransition,
                self.MonitorState,
                self.MonitorHeartBeat,
                self.Slew,
                self.StartUp,
                self.Shutdown,
                self.PrepareForFlatfield,
                self.DryTest,
                self.AOS,
                self.PrepareForVent,
            ]
        )


class MTCS(BaseTCS):
    """High level library for the Main Telescope Control System

    This is the high level interface for interacting with the CSCs that
    control the Main Telescope. Essentially this will allow the user to
    slew and track the telescope.

    This is a placeholder for the Main Telescope Class.

    Parameters
    ----------
    domain: `salobj.Domain`
        Domain to use of the Remotes. If `None`, create a new domain.

    """

    tel_operate_mirror_covers_el = 20.0
    tel_max_el = 85.0

    def __init__(
        self,
        domain: typing.Optional[salobj.Domain] = None,
        log: typing.Optional[logging.Logger] = None,
        intended_usage: typing.Optional[int] = None,
    ) -> None:
        super().__init__(
            components=[
                "MTMount",
                "MTPtg",
                "MTAOS",
                "MTM1M3",
                "MTM2",
                "MTHexapod:1",
                "MTHexapod:2",
                "MTRotator",
                "MTDome",
                "MTDomeTrajectory",
            ],
            domain=domain,
            log=log,
            intended_usage=intended_usage,
            concurrent_operation=False,
        )

        self.open_dome_shutter_time = 1200.0
        self.timeout_hardpoint_test_status = 1200.0
        # There is a race condition when commanding the mount
        # to a new target, which is the time it takes for it
        # to start moving after we send the command to the pointing.
        # This timeout expresses how long to wait when handling this
        # race condition.
        self.mtmount_race_condition_timeout = 3.0
        # Similar to the mtmount_race_condition_timeout, this is
        # used to check the in position event race condition for
        # the hexapod when checking if it is ready to take data.
        self.hexapod_ready_to_take_data_timeout = 0.5
        # Timeout specific to the hexapods move.
        self.hexapod_movement_timeout = 300.0
        # Similar to the mtmount_race_condition_timeout, this is
        # used to check the in position event race condition for
        # the hexapods when checking if it is in position.
        self.hexapod_race_condition_timeout = 1.0
        # Similar to the mtmount_race_condition_timeout, this is
        # used to check the in position event race condition for
        # the rotator when checking if it is in position.
        self.mtrotator_race_condition_timeout = 3.0

        # Used for daytime telescope and dome checkout.
        self.tel_park_el = 80.0
        self.tel_park_az = 150.0
        self.tel_park_rot = 0.0

        self.tel_flat_el = 22.7
        self.tel_flat_az = -126.2
        self.tel_open_az = 150.0
        self.tel_open_el = 70.0
        self.tel_settle_time = 3.0
        self.tel_operate_dome_shutter_el = 5.0

        # Tolerance to the rotator position for move commands.
        self.rotator_position_tolerance = 0.1

        self.dome_open_az = 150.0
        self.dome_park_az = 285.0
        self.dome_park_el = 80.0
        self.dome_flat_az = 20.0
        self.dome_flat_el = self.dome_park_el
        self.dome_slew_tolerance = Angle(1.5 * u.deg)
        self.home_dome_az = 328.0

        # TODO (DM-45609): This is an initial guess for the time it takes the
        #  dome to park. It might need updating.
        self.park_dome_timeout = 600
        self.move_dome_timeout = 600
        # At the nominal AMCS velocity of 1.5 deg/s, a 180-degree slew takes
        # at least 120 seconds. Allow additional time for acceleration,
        # deceleration, settling, and telemetry updates.
        self.dome_azel_in_position_timeout = 180.0

        self.home_both_axes_timeout = 300.0

        self._dome_az_in_position: typing.Union[None, asyncio.Event] = None
        self._dome_el_in_positio: typing.Union[None, asyncio.Event] = None

        self.dome_az_unpark_offset = 0.1  # A small move to un-park the Dome

        # timeout to raise m1m3, in seconds.
        self.m1m3_raise_timeout = 600.0
        # time it takes for m1m3 to settle after a slew finishes.
        self.m1m3_settle_time = 0.0

        # Telescope minimum elevation to raise M1M3.
        self.m1m3_tel_min_el_to_raise = 20.0

        # Tolerance on the stability of the balance force magnitude
        self.m1m3_force_magnitude_stable_tolerance = 50.0

        self._m1m3_actuator_id_index_table: dict[int, int] = dict(
            [(fa.actuator_id, fa.index) for fa in FATable]
        )
        self._m1m3_actuator_id_sindex_table: dict[int, int] = dict(
            [(fa.actuator_id, fa.s_index) for fa in FATable if fa.s_index is not None]
        )
        self.m1m3_bump_test_testing_states = {
            MTM1M3.BumpTest.TRIGGERED,
            MTM1M3.BumpTest.TESTINGPOSITIVE,
            MTM1M3.BumpTest.TESTINGPOSITIVEWAIT,
            MTM1M3.BumpTest.TESTINGNEGATIVE,
            MTM1M3.BumpTest.TESTINGNEGATIVEWAIT,
        }

        # Mirror covers operation timeout, in seconds.
        self.mirror_covers_timeout = 120.0

        # AOS enable / disable closed loop timeout, in seconds.
        self.aos_closed_loop_timeout = 100.0

        try:
            self._create_asyncio_events()
        except RuntimeError:
            self.log.error(
                """Could not create asyncio events. Event loop is probably not running and cannot
                create one. Class may not work. If this is a unit test call `_create_asyncio_events`
                once an event loop is established.
                """
            )

    def _create_asyncio_events(self) -> None:
        """Create asyncio event loop for internal data."""
        self._dome_az_in_position = asyncio.Event()
        self._dome_az_in_position.clear()

        self._dome_el_in_position = asyncio.Event()
        self._dome_el_in_position.clear()

        # Lock to synchronize AOS corrections being applied.
        self._aos_corrections_lock = asyncio.Lock()

    async def enable_ccw_following(self) -> None:
        """Enable camera cable wrap following the rotator."""

        self.log.info("Enabling CCW following.")

        await self.rem.mtmount.cmd_enableCameraCableWrapFollowing.start(
            timeout=self.fast_timeout
        )

    async def disable_ccw_following(self) -> None:
        """Disable camera cable wrap following the rotator."""

        self.log.warning("Disabling CCW following, slew activities will fail.")

        await self.rem.mtmount.cmd_disableCameraCableWrapFollowing.start(
            timeout=self.fast_timeout
        )

    async def _slew_to(
        self,
        slew_cmd: typing.Any,
        slew_timeout: float,
        offset_cmd: typing.Any = None,
        stop_before_slew: bool = False,
        wait_settle: bool = True,
        check: typing.Any = None,
    ) -> None:
        """Encapsulate "slew" activities.

        Parameters
        ----------
        slew_cmd : `coro`
            One of the slew commands from the mtptg remote. Command need to be
            setup before calling this method.
        slew_timeout : `float`
            Expected slewtime (seconds).
        stop_before_slew : `bool`
            Before starting a slew, send a stop target event?
        wait_settle : `bool`
            Once the telescope report in position, add an additional wait
            before returning? The time is controlled by the internal variable
            `self.tel_settle_time`.
        check : `types.SimpleNamespace` or `None`, optional
            Override internal `check` attribute with a user-provided one.
            By default (`None`) use internal attribute.
        """

        assert self._dome_az_in_position is not None

        _check = copy.copy(self.check) if check is None else copy.copy(check)

        ccw_following = await self.rem.mtmount.evt_cameraCableWrapFollowing.aget(
            timeout=self.fast_timeout
        )

        if not ccw_following.enabled:
            raise RuntimeError(
                "CCW Following Disabled (MTMount). "
                "Check telemetry; re-enable to resume."
            )

        if stop_before_slew:
            try:
                await self.stop_tracking()

            except Exception:
                self.log.exception("Error stop tracking.")

        track_id = next(self.track_id_gen)

        try:
            current_target = await self.rem.mtmount.evt_target.aget(
                timeout=self.fast_timeout
            )
            if track_id <= current_target.trackId:
                self.track_id_gen = utils.index_generator(current_target.trackId + 1)
                track_id = next(self.track_id_gen)

        except asyncio.TimeoutError:
            pass

        slew_cmd.data.trackId = track_id

        self.log.debug("Sending slew command.")

        if stop_before_slew:
            self.flush_offset_events()
            self.rem.mtrotator.evt_inPosition.flush()

        await asyncio.gather(
            *[
                self.enable_compensation_mode(component)
                for component in self.compensation_mode_components
                if getattr(_check, component)
            ]
        )

        async with self.m1m3_booster_valve():
            for comp in self.components_attr:
                if getattr(_check, comp):
                    self.log.debug(f"Checking state of {comp}.")
                    getattr(self.rem, comp).evt_summaryState.flush()
                    self.scheduled_coro.append(
                        asyncio.create_task(self.check_component_state(comp))
                    )

            await slew_cmd.start(timeout=slew_timeout)
            self._dome_az_in_position.clear()
            if offset_cmd is not None:
                await offset_cmd.start(timeout=self.fast_timeout)

            # Handle the AOS closed loop concurrently with the slew. If a
            # correction is ready (or being processed) it is applied while
            # the telescope is moving. Each future below is resolved with the
            # time (time.monotonic) the component got in position. They are
            # used to avoid starting a correction once the mount is in
            # position and to re-check only the components that were already
            # in position when a correction was applied.
            loop = asyncio.get_running_loop()
            in_position: dict[str, asyncio.Future[float]] = {
                component: loop.create_future()
                for component in ("mtmount", "mthexapod_1", "mthexapod_2")
                if getattr(_check, component)
            }
            handle_aos_close_loop_task = asyncio.create_task(
                self.handle_aos_close_loop(wait=True, in_position=in_position)
            )

            self.log.debug("Scheduling check coroutines")

            # We wait for the mount to be in position first.
            if _check.mtmount:
                self.scheduled_coro.append(
                    asyncio.create_task(
                        self.wait_for_mtmount_inposition(
                            timeout=slew_timeout,
                            wait_settle=wait_settle,
                            in_position=in_position.get("mtmount"),
                        )
                    )
                )

            check_mtdome = _check.mtdome
            _check.mtdome = False
            _check.mtmount = False
            check_tcs_no_dome_no_mount_task = asyncio.create_task(
                self.wait_for_inposition(
                    timeout=slew_timeout,
                    wait_settle=wait_settle,
                    check=_check,
                    in_position=in_position,
                )
            )
            self.scheduled_coro.append(asyncio.create_task(self.monitor_position()))

            for task in asyncio.as_completed(self.scheduled_coro):
                try:
                    await task
                except BaseException as e:
                    await self.cancel_not_done(self.scheduled_coro)
                    check_tcs_no_dome_no_mount_task.cancel()
                    handle_aos_close_loop_task.cancel()
                    for future in in_position.values():
                        future.cancel()
                    raise e
                else:
                    self.log.info("Mount in position.")
                    break

            # Now that the mount is in position we wait for everything else
            # on TCS minus dome.
            self.scheduled_coro = [
                task for task in self.scheduled_coro if not task.done()
            ]

            self.scheduled_coro.append(check_tcs_no_dome_no_mount_task)

            wait_for_dome_inposition_task = (
                asyncio.create_task(self.wait_for_dome_inposition(timeout=slew_timeout))
                if check_mtdome
                else utils.make_done_future()
            )

            # Before exiting the m1m3 booster valve, check status of the AOS
            # correction. Acquiring the lock guarantees we don't cancel the
            # task while it is applying a correction (or re-checking the mount
            # in position after one). If it is still waiting for the MTAOS to
            # finish processing, give up; the correction is left for later.
            async with self._aos_corrections_lock:
                if not handle_aos_close_loop_task.done():
                    self.log.info(
                        "AOS correction not ready by the time the mount got in "
                        "position; skipping."
                    )
                    handle_aos_close_loop_task.cancel()
            await asyncio.wait([handle_aos_close_loop_task])
            if (
                not handle_aos_close_loop_task.cancelled()
                and handle_aos_close_loop_task.exception() is not None
            ):
                self.log.error(
                    "Failed to handle AOS closed loop during slew; continuing.",
                    exc_info=handle_aos_close_loop_task.exception(),
                )

        self.log.info("Waiting for remaining TCS components to be in position.")
        await self.process_as_completed(self.scheduled_coro)
        self.scheduled_coro = [task for task in self.scheduled_coro if not task.done()]
        self.scheduled_coro.append(wait_for_dome_inposition_task)
        if check_mtdome:
            self.log.info("Waiting for dome to be in position.")
        await self.process_as_completed(self.scheduled_coro)

    async def handle_aos_close_loop(
        self,
        wait: bool = False,
        in_position: dict[str, asyncio.Future[float]] | None = None,
        timeout: float | None = None,
    ) -> bool:
        """Handle MTAOS close loop.

        This method checks if MTAOS corrections are ready to be applied
        and instruct the MTAOS to apply them.

        It is a no-op if MTAOS is idle.

        The correction is only issued if the mount is tracking, otherwise the
        hexapods do not handle it correctly. The mount is considered to be
        tracking if it publishes a new target event with a finite elevation.
        If not, the correction is skipped.

        Parameters
        ----------
        wait : `bool`, optional
            If the MTAOS is waiting for an image or processing a correction,
            wait for the correction to be ready and apply it? Default: False.
        in_position : `dict` [`str`, `asyncio.Future` [`float`]] or `None`
            Used when this method runs concurrently with a slew. Maps the
            components the slew is waiting for (``mtmount``, ``mthexapod_1``
            and/or ``mthexapod_2``) to futures resolved with the time
            (`time.monotonic`) each one reported in position.

            - If the ``mtmount`` future is done before the correction is
              issued, the correction is skipped and left for a later call,
              since applying it would introduce a pointing offset after the
              mount is in position.
            - After the correction, wait again for every component whose
              future was resolved before the correction completed. The
              correction moves the hexapods and (through the pointing
              correction) the mount, and both acknowledge the commands before
              the motion completes, so an in position reported before then
              may be stale. Components not yet in position are left to the
              slew's own wait.
        timeout : `float` or `None`, optional
            How long to wait for each MTAOS closed loop state transition when
            ``wait=True`` (in seconds). Default: ``self.long_timeout``.

        Returns
        -------
        `bool`
            `True` if a correction was issued, `False` otherwise.
        """
        self.rem.mtaos.evt_closedLoopState.flush()
        closed_loop_state = await self.rem.mtaos.evt_closedLoopState.aget(
            timeout=self.fast_timeout
        )
        state = MTAOS.ClosedLoopState(closed_loop_state.state)

        wait_initial_states = {
            MTAOS.ClosedLoopState.PROCESSING,
            MTAOS.ClosedLoopState.WAITING_IMAGE,
        }

        if wait and state in wait_initial_states:
            self.log.info(
                f"Closed loop state is {state!r} and {wait=}; waiting for correction."
            )
            _timeout = self.long_timeout if timeout is None else timeout
            try:
                while state in wait_initial_states:
                    closed_loop_state = await self.rem.mtaos.evt_closedLoopState.next(
                        flush=False, timeout=_timeout
                    )
                    state = MTAOS.ClosedLoopState(closed_loop_state.state)
            except asyncio.TimeoutError:
                self.log.warning(
                    f"No closed loop state transition after {_timeout}s while "
                    f"{state=!r}; continuing."
                )
                return False

        if state != MTAOS.ClosedLoopState.WAITING_APPLY:
            self.log.info(f"Closed loop state is {state!r}; nothing to do.")
            return False

        _in_position = dict() if in_position is None else in_position

        # Hold the lock while deciding, issuing the correction and, if needed,
        # re-checking components in position, so a concurrent slew can wait
        # for the whole operation to finish before moving on.
        async with self._aos_corrections_lock:
            # Need to make sure mount is actually tracking,
            # otherwise the correction is not handled correctly by
            # the hexapods.
            try:
                mtmount_target = await self.rem.mtmount.evt_target.next(
                    flush=True, timeout=self.fast_timeout
                )
                if not np.isfinite(mtmount_target.elevation):
                    self.log.info(
                        "MTMount target elevation is not a finite number. "
                        "Likely not tracking; skipping to avoid wrong hexapod behavior."
                    )
                    return False
            except asyncio.TimeoutError:
                self.log.info(
                    "No new target event from the mount. "
                    "Likely not tracking; skipping to avoid wrong hexapod behavior."
                )
                return False
            mount_in_position = _in_position.get("mtmount")
            if mount_in_position is not None and mount_in_position.done():
                self.log.info(
                    "Closed loop state is WAITING_APPLY but mount is already in "
                    "position; skipping correction to avoid a pointing offset."
                )
                return False

            self.log.info("Closed loop state is WAITING_APPLY; issuing correction.")
            await self.rem.mtaos.cmd_issueCorrection.start(timeout=self.long_timeout)
            correction_done_time = time.monotonic()

            recheck_components = [
                component
                for component, future in _in_position.items()
                if future.done()
                and not future.cancelled()
                and future.result() < correction_done_time
            ]
            if recheck_components:
                self.log.info(
                    f"{', '.join(recheck_components)} reported in position before "
                    "the AOS correction completed; waiting for in position again."
                )
                recheck = types.SimpleNamespace(
                    mtmount="mtmount" in recheck_components,
                    mtdome=False,
                    mtrotator=False,
                    mthexapod_1="mthexapod_1" in recheck_components,
                    mthexapod_2="mthexapod_2" in recheck_components,
                )
                await self.wait_for_inposition(
                    timeout=self.long_timeout, wait_settle=False, check=recheck
                )

        return True

    async def wait_for_hexapod_inposition(
        self,
        component: str,
        timeout: float,
        in_position: asyncio.Future[float] | None = None,
    ) -> str:
        """Wait for a hexapod to be in position.

        Parameters
        ----------
        component : `str`
            Hexapod component attribute name, ``mthexapod_1`` (Camera Hexapod)
            or ``mthexapod_2`` (M2 Hexapod).
        timeout : `float`
            How long to wait for in position (in seconds).
        in_position : `asyncio.Future` [`float`] or `None`, optional
            If given, resolved with the time (`time.monotonic`) the hexapod
            got in position.

        Returns
        -------
        `str`
            Message indicating the hexapod is in position.
        """
        component_names = dict(mthexapod_1="Camera Hexapod", mthexapod_2="M2 Hexapod")
        in_position_result = await self._handle_in_position(
            in_position_event=getattr(self.rem, component).evt_inPosition,
            timeout=timeout,
            settle_time=0.0,
            component_name=component_names[component],
            race_condition_timeout=self.hexapod_race_condition_timeout,
        )
        self._resolve_in_position(in_position)
        return in_position_result

    async def wait_for_inposition(
        self,
        timeout: float,
        wait_settle: bool = True,
        check: typing.Optional[typing.Any] = None,
        in_position: dict[str, asyncio.Future[float]] | None = None,
    ) -> typing.List[str]:
        """Wait for Mount, Dome and Rotator to be in position.

        Parameters
        ----------
        timeout : `float`
            How long should it wait before timing out.
        wait_settle : `bool`
            After slew complets, add an addional settle wait before returning.
        check : `types.SimpleNamespace` or `None`
            Override `self.check` for defining which resources are used.
        in_position : `dict` [`str`, `asyncio.Future` [`float`]] or `None`
            Futures keyed by component name (``mtmount``, ``mtdome``,
            ``mtrotator``, ``mthexapod_1``, ``mthexapod_2``). Each one is
            resolved with the time (`time.monotonic`) its component got in
            position. Components without an entry are waited for but not
            recorded.

        Returns
        -------
        status : `list` of `str`
            String with final status.
        """
        # Creates a copy of check so it can be freely modified to control what
        # needs to be verified at each stage of the process.
        _check = copy.copy(self.check) if check is None else copy.copy(check)
        _in_position = dict() if in_position is None else in_position

        status_tasks: typing.List[asyncio.Task] = list()

        if _check.mtmount:
            # Note that this event comes from MTMount not NewMTMount,
            # but it is actually started by MTMount. For now MTMount should
            # always be unchecked and we will use NewMTMount to manage that.
            status_tasks.append(
                asyncio.create_task(
                    self.wait_for_mtmount_inposition(
                        timeout,
                        wait_settle,
                        in_position=_in_position.get("mtmount"),
                    )
                )
            )

        if _check.mtdome:
            status_tasks.append(
                asyncio.create_task(
                    self.wait_for_dome_inposition(
                        timeout, in_position=_in_position.get("mtdome")
                    )
                )
            )

        if _check.mtrotator:
            status_tasks.append(
                asyncio.create_task(
                    self.wait_for_rotator_inposition(
                        timeout, in_position=_in_position.get("mtrotator")
                    )
                )
            )

        for hexapod in ("mthexapod_1", "mthexapod_2"):
            if getattr(_check, hexapod):
                status_tasks.append(
                    asyncio.create_task(
                        self.wait_for_hexapod_inposition(
                            hexapod,
                            timeout=timeout,
                            in_position=_in_position.get(hexapod),
                        )
                    )
                )
        status: typing.List[str] = []
        for s in await asyncio.gather(*status_tasks):
            status.append(f"{s!r}")

        return status

    async def monitor_position(self, check: typing.Optional[typing.Any] = None) -> None:
        """Monitor MTCS axis position.

        Monitor/log a selected set of axis from the main telescope. This is
        useful during slew activities to make sure everything is going as
        expected.

        Parameters
        ----------
        check : `types.SimpleNamespace` or `None`
            Override `self.check` for defining which resources are used.
        """

        assert self._dome_az_in_position is not None
        assert self._dome_el_in_position is not None
        # Creates a copy of check so it can be freely modified to control what
        # needs to be verified at each stage of the process.
        _check = copy.copy(self.check) if check is None else copy.copy(check)

        self.log.debug("Monitor position started.")

        # xml 7.1/8.0 backward compatibility
        mtmount_actual_position_name = "actualPosition"

        if _check.mtmount:
            self.log.debug("Waiting for Target event from mtmount.")
            try:
                target = await self.rem.mtmount.evt_target.next(
                    flush=True, timeout=self.long_timeout
                )
                self.log.debug(f"Mount target: {target}")
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Not receiving target events from the NewMTMount. "
                    "Check component for errors."
                )
            if not hasattr(
                self.rem.mtmount.tel_azimuth.DataType(), mtmount_actual_position_name
            ):
                self.log.debug("Running in xml 7.1 compatibility mode.")
                mtmount_actual_position_name = "angleActual"

        while True:
            status = ""

            if _check.mtmount:
                target, tel_az, tel_el = await asyncio.gather(
                    self.rem.mtmount.evt_target.next(
                        flush=True, timeout=self.long_timeout
                    ),
                    self.rem.mtmount.tel_azimuth.next(
                        flush=True, timeout=self.fast_timeout
                    ),
                    self.rem.mtmount.tel_elevation.next(
                        flush=True, timeout=self.fast_timeout
                    ),
                )
                tel_az_actual_position = getattr(tel_az, mtmount_actual_position_name)
                tel_el_actual_position = getattr(tel_el, mtmount_actual_position_name)
                distance_az = angle_diff(target.azimuth, tel_az_actual_position)
                distance_el = angle_diff(target.elevation, tel_el_actual_position)
                status += (
                    f"[Tel]: Az = {tel_az_actual_position:+08.3f}[{distance_az.deg:+6.1f}]; "
                    f"El = {tel_el_actual_position:+08.3f}[{distance_el.deg:+6.1f}] "
                )

            if _check.mtrotator:
                rotation_data = await self.rem.mtrotator.tel_rotation.next(
                    flush=True, timeout=self.fast_timeout
                )
                distance_rot = angle_diff(
                    rotation_data.demandPosition, rotation_data.actualPosition
                )
                status += f"[Rot]: {rotation_data.demandPosition:+08.3f}[{distance_rot.deg:+6.1f}] "

            if _check.mtdome:
                dome_az = await self.rem.mtdome.tel_azimuth.next(
                    flush=True, timeout=self.fast_timeout
                )
                dome_az_diff = angle_diff(
                    dome_az.positionActual, dome_az.positionCommanded
                )

                if np.abs(dome_az_diff) < self.dome_slew_tolerance:
                    self._dome_az_in_position.set()

                if False:
                    # TODO (DM-44014): Re-enable when MTDome is handling
                    # lightWindScreen

                    dome_el = await self.rem.mtdome.tel_lightWindScreen.next(
                        flush=True, timeout=self.fast_timeout
                    )

                    dome_el_diff = angle_diff(
                        dome_el.positionActual, dome_el.positionCommanded
                    )
                    if np.abs(dome_el_diff) < self.dome_slew_tolerance:
                        self._dome_el_in_position.set()

                # TODO (DM-44014): Remove line below.
                self._dome_el_in_position.set()

                status += (
                    f"[Dome] Az = {dome_az.positionActual:+08.3f} "
                    f"[{dome_az_diff:+08.3f}::{self.dome_slew_tolerance}]"
                    # TODO (DM-44014): Uncomment when MTDome is handling
                    # lightWindScreen
                    # f"El = {dome_el.positionActual:+08.3f} "
                )

            if len(status) > 0:
                self.log.debug(status)

            await asyncio.sleep(self.fast_timeout)

    async def wait_for_mtmount_inposition(
        self,
        timeout: float,
        wait_settle: bool = True,
        in_position: asyncio.Future[float] | None = None,
    ) -> None:
        """Wait for the MTMount `inPosition` event.

        Parameters
        ----------
        timeout: `float`
            How to to wait for mount to be in position (in seconds).
        wait_settle: `bool`
            After receiving the in position command add an addional settle
            wait? (default: True)
        in_position : `asyncio.Future` [`float`] or `None`, optional
            If given, resolved with the time (`time.monotonic`) the mount got
            in position.
        """

        self.log.debug("Wait for mtmount in position events.")

        await asyncio.gather(
            self._handle_in_position(
                self.rem.mtmount.evt_elevationInPosition,
                timeout=timeout,
                settle_time=0.0,
                component_name="MTMount elevation",
                race_condition_timeout=self.mtmount_race_condition_timeout,
            ),
            self._handle_in_position(
                self.rem.mtmount.evt_azimuthInPosition,
                timeout=timeout,
                settle_time=0.0,
                component_name="MTMount azimuth",
                race_condition_timeout=self.mtmount_race_condition_timeout,
            ),
        )
        self._resolve_in_position(in_position)

    async def wait_for_dome_inposition(
        self,
        timeout: float,
        wait_settle: bool = True,
        in_position: asyncio.Future[float] | None = None,
    ) -> str:
        """Wait for the Dome to be in position.

        Parameters
        ----------
        timeout: `float`
            How to wait for mount to be in position (in seconds).
        wait_settle: `bool`
            After receiving the in position command, add an additional settle
            wait? (default: True)
        in_position : `asyncio.Future` [`float`] or `None`, optional
            If given, resolved with the time (`time.monotonic`) the dome got
            in position.

        Returns
        -------
        ret_val : `str`
            String indicating that dome is in position.
        """
        self.rem.mtdometrajectory.evt_telescopeVignetted.flush()

        telescope_vignetted = (
            await self.rem.mtdometrajectory.evt_telescopeVignetted.aget(
                timeout=self.fast_timeout
            )
        )
        vignetted = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.vignetted)
        azimuth = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.azimuth)
        elevation = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.elevation)
        shutter = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.shutter)

        while vignetted != MTDomeTrajectory.TelescopeVignetted.NO:
            self.log.debug(
                f"Telescope vignetted: {vignetted=!r}, {azimuth=!r}, {elevation!r} and {shutter!r}."
            )
            telescope_vignetted = (
                await self.rem.mtdometrajectory.evt_telescopeVignetted.next(
                    flush=False, timeout=timeout
                )
            )
            vignetted = MTDomeTrajectory.TelescopeVignetted(
                telescope_vignetted.vignetted
            )
            azimuth = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.azimuth)
            elevation = MTDomeTrajectory.TelescopeVignetted(
                telescope_vignetted.elevation
            )
            shutter = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.shutter)

        self.log.info(
            f"MTDome in position: {vignetted=!r}, {azimuth=!r}, {elevation!r} and {shutter!r}."
        )
        self._resolve_in_position(in_position)

        return "MTDome in position."

    async def wait_for_dome_azel_inposition(self, timeout: float | None = None) -> str:
        """Wait for dome azimuth and elevation alignment.

        This method ignores shutter vignetting so it can be used while the
        dome shutters are closed.

        An ``UNKNOWN`` elevation vignetting is accepted, and logged, because
        MTDome does not handle the light wind screen yet (DM-44014) and
        MTDomeTrajectory cannot report the elevation alignment.

        Parameters
        ----------
        timeout : `float`, optional
            Maximum time to wait for a new telescope-vignetting event.
            Defaults to ``self.dome_azel_in_position_timeout``.

        Returns
        -------
        ret_val : `str`
            String indicating that the dome azimuth and elevation are in
            position.

        Raises
        ------
        RuntimeError
            If no new telescope-vignetting event is received within
            ``timeout`` while the dome is not aligned with the telescope.
        """
        if timeout is None:
            timeout = self.dome_azel_in_position_timeout

        # TODO (DM-44014): Remove UNKNOWN when MTDome is handling
        # lightWindScreen.
        accepted_elevation = {
            MTDomeTrajectory.TelescopeVignetted.NO,
            MTDomeTrajectory.TelescopeVignetted.UNKNOWN,
        }

        self.rem.mtdometrajectory.evt_telescopeVignetted.flush()

        telescope_vignetted = (
            await self.rem.mtdometrajectory.evt_telescopeVignetted.aget(
                timeout=self.fast_timeout
            )
        )
        azimuth = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.azimuth)
        elevation = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.elevation)

        while (
            azimuth != MTDomeTrajectory.TelescopeVignetted.NO
            or elevation not in accepted_elevation
        ):
            self.log.debug(
                "Waiting for MTDome alignment: "
                f"{azimuth=!r} and {elevation=!r}. "
                "Shutter vignetting is ignored."
            )
            try:
                telescope_vignetted = (
                    await self.rem.mtdometrajectory.evt_telescopeVignetted.next(
                        flush=False, timeout=timeout
                    )
                )
            except asyncio.TimeoutError as timeout_error:
                raise RuntimeError(
                    "MTDome did not align with the telescope: no new "
                    f"telescope-vignetting event in {timeout}s. Last reported "
                    f"{azimuth=!r} and {elevation=!r}. Check that dome "
                    "following is enabled and that MTDome and MTDomeTrajectory "
                    "are reporting telemetry."
                ) from timeout_error
            azimuth = MTDomeTrajectory.TelescopeVignetted(telescope_vignetted.azimuth)
            elevation = MTDomeTrajectory.TelescopeVignetted(
                telescope_vignetted.elevation
            )

        if elevation == MTDomeTrajectory.TelescopeVignetted.UNKNOWN:
            self.log.info(
                f"MTDome azimuth aligned with the telescope ({azimuth=!r}), but "
                "elevation vignetting is UNKNOWN. Accepting it because MTDome "
                "does not handle the light wind screen yet (DM-44014)."
            )
        else:
            self.log.info(
                f"MTDome aligned with the telescope: {azimuth=!r} and {elevation=!r}."
            )

        return "MTDome azimuth and elevation in position."

    async def wait_for_rotator_inposition(
        self,
        timeout: float,
        wait_settle: bool = True,
        in_position: asyncio.Future[float] | None = None,
    ) -> str:
        """Wait for the Rotator `inPosition` event.

        Parameters
        ----------
        timeout: `float`
            How to to wait for mount to be in position (in seconds).
        wait_settle: `bool`
            After receiving the in position command add an addional settle
            wait? (default: True)
        in_position : `asyncio.Future` [`float`] or `None`, optional
            If given, resolved with the time (`time.monotonic`) the rotator
            got in position.

        Returns
        -------
        `str`
            Message indicating the component is in position.
        """

        in_position_result = await self._handle_in_position(
            self.rem.mtrotator.evt_inPosition,
            timeout=timeout,
            settle_time=2.0,
            component_name="MTRotator",
            race_condition_timeout=self.mtrotator_race_condition_timeout,
            unreliable_in_position=True,
        )

        tracking_success_position_threshold = (
            await self.rem.mtrotator.evt_configuration.aget(timeout=timeout)
        ).followingErrorThreshold
        target_position = (
            await self.rem.mtrotator.evt_target.aget(timeout=timeout)
        ).position
        current_position = (
            await self.rem.mtrotator.tel_rotation.aget(timeout=timeout)
        ).actualPosition

        while (
            abs(target_position - current_position)
            > tracking_success_position_threshold
        ):
            self.log.debug(
                f"Current rotator position ({current_position:.2f}) "
                f"not in target position ({target_position:.2f}) range "
                f"({tracking_success_position_threshold:.2f}). "
                "Continuing to wait for in position."
            )

            in_position_result = await self._handle_in_position(
                self.rem.mtrotator.evt_inPosition,
                timeout=timeout,
                settle_time=2.0,
                component_name="MTRotator",
                race_condition_timeout=self.mtrotator_race_condition_timeout,
                unreliable_in_position=True,
            )
            target_position = (
                await self.rem.mtrotator.evt_target.aget(timeout=timeout)
            ).position
            current_position = (
                await self.rem.mtrotator.tel_rotation.aget(timeout=timeout)
            ).actualPosition

        self._resolve_in_position(in_position)

        return in_position_result

    async def dome_az_in_position(self) -> str:
        """Wait for `_dome_az_in_position` event to be set and return a string
        indicating the dome azimuth is in position.
        """
        assert self._dome_az_in_position is not None
        await self._dome_az_in_position.wait()
        return "Dome azimuth in position."

    async def dome_el_in_position(self) -> str:
        """Wait for `_dome_el_in_position` event to be set and return a string
        indicating the dome elevation is in position.
        """
        await self._dome_el_in_position.wait()
        return "Dome elevation in position."

    async def wait_for_dome_state(
        self,
        expected_states: set[MTDome.MotionState],
        bad_states: set[MTDome.MotionState],
        timeout: float,
        check_in_position: bool = False,
    ) -> None:
        """Wait for a specific dome state.

        Parameters
        ----------
        expected_states : set[MTDome.MotionState]
            Valid states to transition into while un-parking.
        bad_states : set[MTDome.MotionState]
            States that are not allowed while un-parking and should raise an
            error.
        timeout : float
            Maximum time to wait for the correct state.

        Raises
        ------
        RuntimeError
            If a bad state is encountered or the expected state is not reached
             in time.
        """

        def dome_ready(az_motion: salobj.type_hints.BaseMsgType) -> bool:
            return (
                az_motion.state in expected_states and az_motion.inPosition
                if check_in_position
                else az_motion.state in expected_states
            )

        az_motion = await self.rem.mtdome.evt_azMotion.aget(timeout=timeout)

        while not dome_ready(az_motion):
            az_motion = await self.rem.mtdome.evt_azMotion.next(
                flush=False, timeout=timeout
            )

            if az_motion.state in bad_states:
                raise RuntimeError(
                    f"Dome transitioned to an invalid state: {MTDome.MotionState(az_motion.state).name}"
                )

            self.log.debug(
                f"Dome state: {MTDome.MotionState(az_motion.state).name}, inPosition: {az_motion.inPosition}"
            )

    async def wait_for_shutter_open_state(self, timeout: float) -> None:
        """Wait until both shutter doors are in open-like state.

        This waits on MTDome.evt_shutterMotion and treats a door as
        "open-like" when its MotionState is in {OPEN, STOPPED_BRAKED}.


        Parameters
        ----------
        timeout : float
            Maximum time to wait for convergence to the accepted states.

        Raises
        ------
        RuntimeError
            If a bad state is observed while waiting.
        """

        accepted_states: set[MTDome.MotionState] = {
            MTDome.MotionState.OPEN,
            MTDome.MotionState.STOPPED_BRAKED,
        }
        bad_states: set[MTDome.MotionState] = {
            MTDome.MotionState.ERROR,
            MTDome.MotionState.UNDETERMINED,
            MTDome.MotionState.DISABLING,
            MTDome.MotionState.DISABLED,
        }

        shutter_evt = await self.rem.mtdome.evt_shutterMotion.aget(timeout=timeout)
        states = [MTDome.MotionState(val) for val in shutter_evt.state]

        while not all(st in accepted_states for st in states):
            if any(st in bad_states for st in states):
                raise RuntimeError(
                    "MTDome shutter transitioned into a bad state while "
                    f"waiting for open state: {[st.name for st in states]}"
                )

            self.log.debug(
                "Waiting for shutter open state; "
                f"states={[st.name for st in states]}"
            )

            shutter_evt = await self.rem.mtdome.evt_shutterMotion.next(
                flush=False, timeout=timeout
            )
            states = [MTDome.MotionState(val) for val in shutter_evt.state]

        self.log.info(
            "Shutter doors reached open states: " f"{[st.name for st in states]}"
        )

    async def wait_for_shutter_close_state(self, timeout: float) -> None:
        """Wait until both shutter doors are in closed-like state.

        This waits on MTDome.evt_shutterMotion and treats a door as
        "closed-like" when its MotionState is in {CLOSED, STOPPED_BRAKED}.

        Parameters
        ----------
        timeout : float
            Maximum time to wait for convergence to the accepted states.

        Raises
        ------
        RuntimeError
            If a bad state is observed while waiting.
        """

        accepted_states: set[MTDome.MotionState] = {
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.STOPPED_BRAKED,
        }
        bad_states: set[MTDome.MotionState] = {
            MTDome.MotionState.ERROR,
            MTDome.MotionState.UNDETERMINED,
            MTDome.MotionState.DISABLING,
            MTDome.MotionState.DISABLED,
        }

        shutter_evt = await self.rem.mtdome.evt_shutterMotion.aget(timeout=timeout)
        states = [MTDome.MotionState(val) for val in shutter_evt.state]

        while not all(st in accepted_states for st in states):
            if any(st in bad_states for st in states):
                raise RuntimeError(
                    "MTDome shutter transitioned into a bad state while "
                    f"waiting for closed-like: {[st.name for st in states]}"
                )

            self.log.debug(
                "Waiting for shutter closed state; "
                f"states={[st.name for st in states]}"
            )

            shutter_evt = await self.rem.mtdome.evt_shutterMotion.next(
                flush=False, timeout=timeout
            )
            states = [MTDome.MotionState(val) for val in shutter_evt.state]

        self.log.info(
            "Shutter doors reached closed states: " f"{[st.name for st in states]}"
        )

    async def park_dome(self) -> None:
        """Park the dome by moving it to the park azimuth."""
        self.log.info("Parking dome")

        await self.assert_all_enabled(
            message="All components need to be enabled for parking the Dome."
        )

        # check first if Dome is already in PARKED state
        az_motion = await self.rem.mtdome.evt_azMotion.aget(timeout=self.fast_timeout)

        if az_motion.state == MTDome.MotionState.PARKED:
            self.log.info("Dome is already in PARKED state.")
        else:
            self.rem.mtdome.evt_azMotion.flush()

            await self.rem.mtdome.cmd_park.start(timeout=self.long_timeout)

            # Define expected and bad states for parking
            expected_states = {MTDome.MotionState.PARKED}
            bad_states = {
                MTDome.MotionState.ERROR,
                MTDome.MotionState.UNDETERMINED,
                MTDome.MotionState.DISABLED,
                MTDome.MotionState.DISABLING,
            }

            self.log.info("Waiting for dome to reach the PARKED state.")

            await self.wait_for_dome_state(
                expected_states,
                bad_states,
                timeout=self.park_dome_timeout,
                check_in_position=True,
            )

    async def unpark_dome(self) -> None:
        """Un-Park the dome by moving it a small delta amount."""

        await self.assert_all_enabled(
            message="All components need to be enabled for un-parking the Dome."
        )

        self.log.debug("Checking if the dome is currently PARKED.")
        az_motion = await self.rem.mtdome.evt_azMotion.aget(timeout=self.fast_timeout)

        if az_motion.state == MTDome.MotionState.PARKED:
            self.log.info("Dome is currently PARKED. Proceeding to un-park.")

            current_position = await self.rem.mtdome.tel_azimuth.aget(
                timeout=self.fast_timeout
            )

            unparked_position = (
                current_position.positionActual + self.dome_az_unpark_offset
            )

            self.rem.mtdome.evt_azMotion.flush()

            # We don't specify the dome velocity as it defaults to
            # zero, which is what we want.
            await self.rem.mtdome.cmd_moveAz.set_start(
                position=unparked_position,
                timeout=self.park_dome_timeout,
            )

            # Define expected and bad states for parking
            expected_states = {MTDome.MotionState.MOVING, MTDome.MotionState.CRAWLING}
            bad_states = {
                MTDome.MotionState.ERROR,
                MTDome.MotionState.UNDETERMINED,
                MTDome.MotionState.DISABLED,
                MTDome.MotionState.DISABLING,
                MTDome.MotionState.PARKED,
                MTDome.MotionState.PARKING,
            }

            self.log.info("Waiting for dome to leave the PARKED state.")

            await self.wait_for_dome_state(
                expected_states, bad_states, timeout=self.park_dome_timeout
            )
        else:
            self.log.info("Dome is not in PARKED state. No need to un-park.")

    def set_azel_slew_checks(self, wait_dome: bool) -> typing.Any:
        """Handle azEl slew to wait or not for the dome.

        Parameters
        ----------
        wait_dome : `bool`
            Should the slew wait for the dome?

        Returns
        -------
        check : `types.SimpleNamespace`
            Reformated check namespace.
        """
        check = copy.copy(self.check)
        check.mtdome = wait_dome and self.check.mtdome
        check.mtdometrajectory = wait_dome and self.check.mtdometrajectory
        return check

    async def slew_dome_to(
        self,
        az: float,
        check: typing.Any = None,
        *,
        timeout: float | None = None,
    ) -> None:
        """Utility method to slew dome to a specified position.

        Parameters
        ----------
        az : `float` or `str`
            Azimuth angle for the dome (in deg).
        check : `types.SimpleNamespace` or `None`
            Override `self.check` for defining which resources are used.
        timeout : `float`, optional
            How long to wait for dome to arrive in position.
            Defaults to ``self.move_dome_timeout`` if not provided.

        Raises
        ------
        RuntimeError
            If the `mtdometrajectory` is ignored while the dome following is
            enabled. This is to prevent conflicts between the dome trajectory
            and the dome following features, which could result in unexpected
            behavior while slewing the dome.
        """
        if not getattr(self.check, self.dome_trajectory_name):
            if await self.check_dome_following():
                raise RuntimeError(
                    f"Cannot proceed: '{self.dome_trajectory_name}' is ignored "
                    f"while dome following is enabled. Either disable dome following "
                    f"before running this operation, or remove '{self.dome_trajectory_name}' "
                    f"from the ignore list."
                )

        if timeout is None:
            timeout = self.move_dome_timeout

        self.log.info(f"Slewing MT dome to position az = {az}.")
        await self.assert_all_enabled()

        await self.disable_dome_following(check)

        self.rem.mtdome.evt_azMotion.flush()

        target_az = Angle(az, unit=u.deg).deg
        await self.rem.mtdome.cmd_moveAz.set_start(
            position=target_az, velocity=0.0, timeout=self.long_long_timeout
        )

        # Wait for MT Dome to reach final position
        await self._handle_in_position(
            self.rem.mtdome.evt_azMotion,
            timeout=timeout,
            settle_time=self.tel_settle_time,
            component_name="MTDome",
        )

    async def close_dome(self, force: bool = False) -> None:
        """Method to close dome shutter.

        Warnings
        --------
        The dome shutter should not be closed when the mirror covers are
        retracted. This method will check if the covers are deployed or if the
        telescope is in a safe elevation to continue.

        Raises
        ------
        RuntimeError
            If shutter motion state is neither OPEN nor CLOSED.
            If mirror covers are RETRACTED and telescope elevation is not in
            safe range unless force=True.
        """
        self.rem.mtdome.evt_shutterMotion.flush()
        shutter_state = await self.rem.mtdome.evt_shutterMotion.aget(
            timeout=self.fast_timeout
        )
        shutter_state.state = [
            MTDome.MotionState(value) for value in shutter_state.state
        ]
        self.log.debug(f"Shutter state: {shutter_state.state}")

        accepted_open_states = {
            MTDome.MotionState.OPEN,
            MTDome.MotionState.STOPPED_BRAKED,
        }

        both_doors_open_like = all(
            state in accepted_open_states for state in shutter_state.state
        )

        if both_doors_open_like or force:
            # Issue command only if mirror covers are deployed or if telescope
            # elevation is near horizon or if force = True
            cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                timeout=self.fast_timeout
            )
            elevation = await self.rem.mtmount.tel_elevation.aget(
                timeout=self.fast_timeout
            )

            if (
                cover_state.state == MTMount.DeployableMotionState.DEPLOYED
                or elevation.actualPosition <= self.tel_operate_dome_shutter_el
                or force
            ):
                if force:
                    self.log.warning(
                        "Force-closing MTDome shutter under these conditions: "
                        f"Shutter state: {shutter_state.state}. "
                        f"Mirror covers: {MTMount.DeployableMotionState(cover_state.state)!r}. "
                        f"Telescope elevation: {elevation.actualPosition} deg."
                    )
                else:
                    self.log.info("Closing MTDome shutter.")

                await self.rem.mtdome.cmd_closeShutter.start(
                    timeout=self.open_dome_shutter_time
                )

                # Wait for MT Dome shutter door to reach final state
                await self.wait_for_shutter_close_state(
                    timeout=self.open_dome_shutter_time
                )

                shutter_state = await self.rem.mtdome.evt_shutterMotion.aget(
                    timeout=self.fast_timeout
                )
                self.log.info(f"Shutter state: {shutter_state.state}")

            else:
                raise RuntimeError(
                    "MTDome shutter will not be closed under these conditions: "
                    f"Shutter state: {shutter_state.state}. "
                    f"Mirror covers: {MTMount.DeployableMotionState(cover_state.state)!r}. "
                    f"Telescope elevation: {elevation.actualPosition} deg. "
                    "If you want to force this operation, run close_dome(force=True)."
                )

        elif shutter_state.state == [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]:
            self.log.info("MTDome shutter door is already closed. Ignoring.")

        else:
            raise RuntimeError(
                f"Shutter door state is {shutter_state.state}. "
                f"Expected both doors to be in one of {accepted_open_states}, "
                f"or {[MTDome.MotionState.CLOSED, MTDome.MotionState.CLOSED]}."
            )

    async def close_m1_cover(self) -> None:
        """Method to close mirror covers.

        Warnings
        --------
        The mirror covers should be closed when the telescope is pointing to
        the zenith. The method will check if the telescope is in an operational
        range and, if not, will move the telescope to an operational elevation,
        maintaining the same azimuth before closing the mirror cover. The
        telescope will be left in that same position in the end.

        Raises
        ------
        RuntimeError
            If mirror covers state is neither DEPLOYED nor RETRACTED.
            If mirror system state is FAULT.
        """

        self.rem.mtmount.evt_mirrorCoversMotionState.flush()
        cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
            timeout=self.fast_timeout
        )
        self.log.debug(
            f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
        )

        if cover_state.state == MTMount.DeployableMotionState.DEPLOYED:
            self.log.info("Mirror covers already closed.")
        elif cover_state.state == MTMount.DeployableMotionState.RETRACTED:
            self.log.info("Closing mirror covers.")

            # Mirror covers shall close at zenith pointing.
            if not await self.in_m1_cover_operational_range():
                await self.slew_to_m1_cover_operational_range()
            else:
                await self.stop_tracking()

            try:
                await self.rem.mtmount.cmd_closeMirrorCovers.start(
                    timeout=self.long_long_timeout
                )
            except salobj.AckError as ack:
                self.log.error(
                    f"Closing mirror cover command failed with {ack.ackcmd.ack!r}::{ack.ackcmd.error}. "
                    "Checking state of the system."
                )
                cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                    timeout=self.mirror_covers_timeout
                )
                cover_locks_state = (
                    await self.rem.mtmount.evt_mirrorCoverLocksMotionState.aget(
                        timeout=self.mirror_covers_timeout
                    )
                )
                if (
                    cover_state.state == MTMount.DeployableMotionState.DEPLOYED
                    and cover_locks_state.state
                    == MTMount.DeployableMotionState.RETRACTED
                ):
                    self.log.warning(
                        f"Close mirror cover command failed {ack.ackcmd.ack!r}::{ack.ackcmd.error} "
                        "but mirror cover in the correct state."
                    )
                else:
                    cover_locks_element_state = [
                        MTMount.DeployableMotionState(state)
                        for state in cover_locks_state.elementsState
                    ]
                    cover_element_state = [
                        MTMount.DeployableMotionState(state)
                        for state in cover_state.elementsState
                    ]
                    raise RuntimeError(
                        f"Close mirror cover command failed with {ack.ackcmd.ack!r}::{ack.ackcmd.error}. "
                        f"Mirror cover state: {cover_element_state} expected all to be DEPLOYED. "
                        f"Mirror cover locks state: {cover_locks_element_state} expected all to be RETRACTED."
                    )
            cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                timeout=self.mirror_covers_timeout
            )
            cover_locks_state = (
                await self.rem.mtmount.evt_mirrorCoverLocksMotionState.aget(
                    timeout=self.mirror_covers_timeout
                )
            )
            self.log.info(
                f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
                f"Cover locks state: {MTMount.DeployableMotionState(cover_locks_state.state)!r}"
            )
            while cover_state.state != MTMount.DeployableMotionState.DEPLOYED:
                cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.next(
                    flush=False, timeout=self.mirror_covers_timeout
                )
                self.log.debug(
                    f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
                )

            self.log.info(
                f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
            )
        else:
            raise RuntimeError(
                f"Mirror covers in {MTMount.DeployableMotionState(cover_state.state)!r} "
                f"state. Expected {MTMount.DeployableMotionState.RETRACTED!r} or "
                f"{MTMount.DeployableMotionState.DEPLOYED!r}"
            )

    async def home_dome(self, physical_az: float = 0.0) -> None:
        """Utility method to home dome.

        Parameters
        ----------
        physical_az : `float`
            Azimuth angle of the dome as read by markings (in deg).

        """
        self.log.info("Homing dome")
        reported_az = await self.rem.mtdome.tel_azimuth.aget(timeout=self.fast_timeout)

        offset = physical_az - reported_az.positionActual
        self.log.debug(f"Dome azimuth offset: {offset} degrees")
        target_az = self.home_dome_az - offset
        await self.slew_dome_to(target_az)

        self.rem.mtdome.evt_azMotion.flush()

        await self.rem.mtdome.cmd_stop.set_start(
            engageBrakes=True,
            subSystemIds=MTDome.SubSystemId.AMCS,
            timeout=self.long_long_timeout,
        )
        motion_state = await self.rem.mtdome.evt_azMotion.aget(
            timeout=self.fast_timeout
        )
        while motion_state.state != MTDome.MotionState.STOPPED_BRAKED:
            motion_state = await self.rem.mtdome.evt_azMotion.next(
                flush=False, timeout=self.long_long_timeout
            )
            self.log.debug(f"Motion state: {MTDome.MotionState(motion_state.state)!r}")

        await self.rem.mtdome.cmd_setZeroAz.start(timeout=self.fast_timeout)
        azimuth = await self.rem.mtdome.tel_azimuth.aget(timeout=self.fast_timeout)
        self.log.debug(f"{azimuth.positionActual=}, {azimuth.positionCommanded=}")

    async def home_both_axes(self, homing_attempts: int = 10) -> None:
        """Home both axes of the MTMount with retry logic.

        This method attempts to home both axes multiple times, checking that
        MTMount is enabled and M1M3 is raised before each attempt. The M1M3
        booster valve is activated during homing to protect the mirror.

        Parameters
        ----------
        homing_attempts : `int`, optional
            Number of attempts to home both axes (default: 10, minimum: 1).

        Raises
        ------
        RuntimeError
            If MTMount is not enabled.
            If M1M3 is not raised (ACTIVE or ACTIVEENGINEERING).
            If homing fails after all attempts.
        """
        homing_attempts = max(1, homing_attempts)

        async with self.m1m3_booster_valve():
            for attempt in range(1, homing_attempts + 1):
                await self._assert_mtmount_enabled()
                await self._assert_m1m3_raised()

                self.log.info(
                    f"Homing both axes (attempt {attempt} of {homing_attempts})."
                )
                try:
                    await self.rem.mtmount.cmd_homeBothAxes.start(
                        timeout=self.home_both_axes_timeout
                    )
                    self.log.info("Homing both axes completed successfully.")
                    break
                except Exception:
                    self.log.warning(
                        f"Homing failed on attempt {attempt} of {homing_attempts}. "
                        f"Waiting {self.fast_timeout} s before retrying.",
                        exc_info=True,
                    )
                    await asyncio.sleep(self.fast_timeout)
            else:
                raise RuntimeError(
                    f"Failed to home both axes after {homing_attempts} attempts."
                )

    async def _assert_mtmount_enabled(self) -> None:
        """Assert that MTMount is in the ENABLED state.

        Raises
        ------
        RuntimeError
            If MTMount is not in the ENABLED state.
        """
        summary_state = await self.rem.mtmount.evt_summaryState.aget(
            timeout=self.fast_timeout
        )
        if summary_state.summaryState != salobj.State.ENABLED:
            raise RuntimeError(
                f"MTMount is not enabled (state={salobj.State(summary_state.summaryState)!r}). "
                "Cannot proceed with homing."
            )

    async def _assert_m1m3_raised(self) -> None:
        """Assert that M1M3 is raised (ACTIVE or ACTIVEENGINEERING).

        Raises
        ------
        RuntimeError
            If M1M3 is not in a raised detailed state.
        """
        detailed_state = MTM1M3.DetailedStates(
            (
                await self.rem.mtm1m3.evt_detailedState.aget(timeout=self.fast_timeout)
            ).detailedState
        )
        raised_states = {
            MTM1M3.DetailedStates.ACTIVE,
            MTM1M3.DetailedStates.ACTIVEENGINEERING,
        }
        if detailed_state not in raised_states:
            raise RuntimeError(
                f"M1M3 mirror is not raised (detailed state is {detailed_state.name}). "
                "Please raise M1M3 before homing MTMount."
            )

    async def open_dome_shutter(self, force: bool = False) -> None:
        """Method to open dome shutter.

        Warnings
        --------
        The dome shutter should not be opened when the mirror covers are
        retracted. This method will check if the covers are deployed or if the
        telescope is in a safe elevation to continue.

        Raises
        ------
        RuntimeError
            If shutter motion state is neither OPEN nor CLOSED.
            If mirror covers are RETRACTED and telescope elevation is not in
            safe range unless force=True.
        """
        self.rem.mtdome.evt_shutterMotion.flush()
        shutter_state = await self.rem.mtdome.evt_shutterMotion.aget(
            timeout=self.fast_timeout
        )
        shutter_state.state = [
            MTDome.MotionState(value) for value in shutter_state.state
        ]
        self.log.debug(f"Shutter state: {shutter_state.state}")

        accepted_closed_states = {
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.STOPPED_BRAKED,
        }
        both_doors_closed_like = all(
            state in accepted_closed_states for state in shutter_state.state
        )

        if both_doors_closed_like or force:
            # Issue command only if mirror covers are deployed or if telescope
            # elevation is near horizon or if force = True
            cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                timeout=self.fast_timeout
            )
            elevation = await self.rem.mtmount.tel_elevation.aget(
                timeout=self.fast_timeout
            )

            if (
                cover_state.state == MTMount.DeployableMotionState.DEPLOYED
                or elevation.actualPosition <= self.tel_operate_dome_shutter_el
                or force
            ):
                if force:
                    self.log.warning(
                        "Force-opening MTDome shutter under these conditions: "
                        f"Shutter state: {shutter_state.state}. "
                        f"Mirror covers: {MTMount.DeployableMotionState(cover_state.state)!r}. "
                        f"Telescope elevation: {elevation.actualPosition} deg."
                    )
                else:
                    self.log.info("Opening MTDome shutter.")

                await self.rem.mtdome.cmd_openShutter.start(
                    timeout=self.open_dome_shutter_time
                )

                # Wait for MT Dome shutter door to reach final state
                await self.wait_for_shutter_open_state(
                    timeout=self.open_dome_shutter_time
                )

                shutter_state = await self.rem.mtdome.evt_shutterMotion.aget(
                    timeout=self.fast_timeout
                )
                self.log.info(f"Shutter state: {shutter_state.state}")

            else:
                raise RuntimeError(
                    "MTDome shutter will not be opened under these conditions: "
                    f"Shutter state: {shutter_state.state}. "
                    f"Mirror covers: {MTMount.DeployableMotionState(cover_state.state)!r}. "
                    f"Telescope elevation: {elevation.actualPosition} deg. "
                    "If you want to force this operation, run open_dome_shutter(force=True)."
                )

        elif shutter_state.state == [MTDome.MotionState.OPEN, MTDome.MotionState.OPEN]:
            self.log.info("MTDome shutter door is already open. Ignoring.")

        else:
            raise RuntimeError(
                f"Shutter door state is {shutter_state.state}. "
                f"Expected both doors to be in one of {accepted_closed_states}, "
                f"or {[MTDome.MotionState.OPEN, MTDome.MotionState.OPEN]}."
            )

    async def get_enabled_dome_louvers(self) -> list[MTDome.Louver]:
        """Get the MTDome louvers that are currently enabled.

        Returns
        -------
        `list` of `lsst.ts.xml.enums.MTDome.Louver`
            Louvers whose motion state is not ``DISABLED``.
        """
        louvers_state = await self.rem.mtdome.evt_louversMotion.aget(
            timeout=self.fast_timeout
        )
        return [
            MTDome.Louver(i + 1)
            for i, state in enumerate(louvers_state.state)
            if state != MTDome.MotionState.DISABLED
        ]

    async def assert_dome_louvers_enabled(
        self, louvers: typing.Iterable[MTDome.Louver | str]
    ) -> None:
        """Assert that the given MTDome louvers are all enabled.

        Parameters
        ----------
        louvers : iterable of `lsst.ts.xml.enums.MTDome.Louver` or `str`
            Louvers to check, either as enum members or by name (e.g.
            ``"A1"``).

        Raises
        ------
        RuntimeError
            If any of ``louvers`` is not currently enabled.
        """
        requested_louvers = [
            louver if isinstance(louver, MTDome.Louver) else MTDome.Louver[louver]
            for louver in louvers
        ]
        enabled_louvers = await self.get_enabled_dome_louvers()
        disabled_requested = [
            louver for louver in requested_louvers if louver not in enabled_louvers
        ]
        if disabled_requested:
            raise RuntimeError(
                "The following louvers were requested but are not enabled: "
                f"{[louver.name for louver in disabled_requested]}. "
                "Currently enabled louvers: "
                f"{[louver.name for louver in enabled_louvers]}."
            )

    async def wait_for_louvers_in_position(self, timeout: float) -> None:
        """Wait until all enabled MTDome louvers report ``inPosition``.

        Louvers with a ``DISABLED`` motion state are excluded from the
        check, since they cannot be commanded and their ``inPosition``
        value is not meaningful.

        Parameters
        ----------
        timeout : `float`
            Maximum time to wait for convergence, in seconds.

        Raises
        ------
        RuntimeError
            If a louver transitions to the ``ERROR`` state while waiting.
        """

        def enabled_louvers_in_position(
            louvers_state: salobj.type_hints.BaseMsgType,
        ) -> bool:
            return all(
                in_position
                for state, in_position in zip(
                    louvers_state.state, louvers_state.inPosition
                )
                if state != MTDome.MotionState.DISABLED
            )

        louvers_state = await self.rem.mtdome.evt_louversMotion.aget(timeout=timeout)

        while not enabled_louvers_in_position(louvers_state):
            louvers_state = await self.rem.mtdome.evt_louversMotion.next(
                flush=False, timeout=timeout
            )

            if any(state == MTDome.MotionState.ERROR for state in louvers_state.state):
                raise RuntimeError(
                    "MTDome louvers transitioned to ERROR while waiting to reach "
                    "position: "
                    f"{[MTDome.MotionState(state).name for state in louvers_state.state]}."
                )

            self.log.debug(
                "Waiting for louvers in position; "
                f"state={[MTDome.MotionState(state).name for state in louvers_state.state]}, "
                f"inPosition={louvers_state.inPosition}."
            )

        self.log.info("MTDome louvers are in position.")

    async def open_dome_louvers(self, position: dict[str, float]) -> None:
        """Open (or otherwise position) a set of MTDome louvers.

        Note that while the sun is up, the EAS CSC's dome sun-avoidance
        model may re-cap any louver facing the sun, independent of this
        command.

        Parameters
        ----------
        position : `dict` [`str`, `float`]
            Mapping of louver name (e.g. ``"A1"``, see
            `lsst.ts.xml.enums.MTDome.Louver`) to desired percent-open (0 is
            closed, 100 is fully open). Only the louvers named in
            ``position`` are commanded; all others are left uncommanded
            (``-1``).

        Raises
        ------
        RuntimeError
            If any louver in ``position`` is not currently enabled.
        """
        await self.assert_dome_louvers_enabled(position.keys())

        requested_position = [-1.0] * len(MTDome.Louver)
        for louver_name, value in position.items():
            requested_position[MTDome.Louver[louver_name] - 1] = value

        self.log.info(f"Opening MTDome louvers: {list(position)}.")
        self.rem.mtdome.evt_louversMotion.flush()
        await self.rem.mtdome.cmd_setLouvers.set_start(
            position=requested_position, timeout=self.long_timeout
        )
        await self.wait_for_louvers_in_position(timeout=self.long_timeout)
        self.log.info("MTDome louvers are open.")

    async def close_dome_louvers(self) -> None:
        """Close all enabled MTDome louvers."""
        enabled_louvers = await self.get_enabled_dome_louvers()

        louvers_state = await self.rem.mtdome.evt_louversMotion.aget(
            timeout=self.fast_timeout
        )
        expected_states = [
            (
                MTDome.MotionState.CLOSED
                if MTDome.Louver(i + 1) in enabled_louvers
                else MTDome.MotionState.DISABLED
            )
            for i in range(len(louvers_state.state))
        ]

        if louvers_state.state == expected_states:
            self.log.info("MTDome louvers are already closed.")
            return

        self.log.info("Closing MTDome louvers.")
        self.rem.mtdome.evt_louversMotion.flush()
        await self.rem.mtdome.cmd_closeLouvers.start(timeout=self.long_timeout)
        await self.wait_for_louvers_in_position(timeout=self.long_timeout)
        self.log.info("MTDome louvers are closed.")

    async def open_m1_cover(self) -> None:
        """Method to open mirror covers.

        Warnings
        --------
        The mirror covers should be opened when the telescope is pointing to
        the zenith. The method will check if the telescope is in an operational
        range and, if not, will move the telescope to an operational elevation,
        maintaining the same azimuth before opening the mirror cover. The
        telescope will be left in that same position in the end.

        Raises
        ------
        RuntimeError
            If mirror covers state is neither DEPLOYED nor RETRACTED.
            If mirror system state is FAULT.
        """
        self.rem.mtmount.evt_mirrorCoversMotionState.flush()
        cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
            timeout=self.fast_timeout
        )
        self.log.debug(
            f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
        )

        if cover_state.state == MTMount.DeployableMotionState.RETRACTED:
            self.log.info("Mirror covers already opened.")
        elif cover_state.state == MTMount.DeployableMotionState.DEPLOYED:
            self.log.info("Opening mirror covers.")

            # Mirror covers shall open at zenith pointing.
            if not await self.in_m1_cover_operational_range():
                await self.slew_to_m1_cover_operational_range()
            else:
                await self.stop_tracking()

            try:
                await self.rem.mtmount.cmd_openMirrorCovers.set_start(
                    leaf=MTMount.MirrorCover.ALL, timeout=self.long_long_timeout
                )
            except salobj.AckError as ack:
                self.log.error(
                    f"Open mirror cover command failed with {ack.ackcmd.ack!r}::{ack.ackcmd.result}. "
                    "Checking state of the system."
                )
                cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                    timeout=self.mirror_covers_timeout
                )
                cover_locks_state = (
                    await self.rem.mtmount.evt_mirrorCoverLocksMotionState.aget(
                        timeout=self.mirror_covers_timeout
                    )
                )
                if (
                    cover_state.state == MTMount.DeployableMotionState.RETRACTED
                    and cover_locks_state.state
                    == MTMount.DeployableMotionState.DEPLOYED
                ):
                    self.log.warning(
                        f"Open mirror cover command failed {ack.ackcmd.ack!r}::{ack.ackcmd.error} "
                        "but mirror cover in the correct state."
                    )
                else:
                    cover_locks_element_state = [
                        MTMount.DeployableMotionState(state)
                        for state in cover_locks_state.elementsState
                    ]
                    cover_element_state = [
                        MTMount.DeployableMotionState(state)
                        for state in cover_state.elementsState
                    ]
                    raise RuntimeError(
                        f"Open mirror cover command failed with {ack.ackcmd.ack!r}::{ack.ackcmd.error}. "
                        f"Mirror cover state: {cover_element_state} "
                        f"Mirror cover locks state: {cover_locks_element_state} "
                    )
            cover_state = await self.rem.mtmount.evt_mirrorCoversMotionState.aget(
                timeout=self.mirror_covers_timeout
            )
            cover_locks_state = (
                await self.rem.mtmount.evt_mirrorCoverLocksMotionState.aget(
                    timeout=self.mirror_covers_timeout
                )
            )
            self.log.info(
                f"Cover state: {MTMount.DeployableMotionState(cover_state.state)!r}"
                f"Cover locks state: {MTMount.DeployableMotionState(cover_locks_state.state)!r}"
            )

        else:
            raise RuntimeError(
                f"Mirror covers in {MTMount.DeployableMotionState(cover_state.state)!r} "
                f"state. Expected {MTMount.DeployableMotionState.RETRACTED!r} or "
                f"{MTMount.DeployableMotionState.DEPLOYED!r}"
            )

    async def slew_to_m1_cover_operational_range(self) -> None:
        """Slew the telescope to safe range for mirror covers operation.

        This method will slew the telescope to a safe elevation to perform
        mirror covers operations. It should be used in combination with the
        in_m1_covers_operational_range method.

        """
        self.log.debug(
            "Slewing telescope to operational range for mirror covers operation."
        )
        azimuth = await self.rem.mtmount.tel_azimuth.aget(timeout=self.fast_timeout)
        rotation_data = await self.rem.mtrotator.tel_rotation.aget(
            timeout=self.fast_timeout
        )

        await self.point_azel(
            target_name="Mirror covers operation",
            az=azimuth.actualPosition,
            el=self.tel_operate_mirror_covers_el,
            rot_tel=rotation_data.actualPosition,
            wait_dome=False,
        )
        await self.stop_tracking()

    async def in_m1_cover_operational_range(self) -> bool:
        """Check if MTMount is in safe range for mirror covers operation.

        Returns
        -------
        elevation_in_range: `bool`
            Returns `True` when telescope elevation is in safe range for
            mirror covers operation.

        """
        elevation = await self.rem.mtmount.tel_elevation.aget(timeout=self.fast_timeout)

        return elevation.actualPosition >= self.tel_operate_mirror_covers_el

    async def park_mount(self, position: MTMount.ParkPosition) -> None:
        """Park the TMA in the selected position.

        Parameters
        ----------
        position : `MTMount.ParkPosition`
            The position to park the TMA.
        """

        await self.assert_all_enabled(
            message="All components need to be enabled for parking the TMA."
        )

        await self.rem.mtmount.cmd_park.start(
            position=position, timeout=self.long_timeout
        )

    async def unpark_mount(self) -> None:
        """Un-park the TMA."""

        await self.assert_all_enabled(
            message="All components need to be enabled for unparking the TMA."
        )

        await self.rem.mtmount.cmd_unpark.start(timeout=self.long_timeout)

    async def prepare_for_flatfield(
        self, check: typing.Any = None, homing_attempts: int = 10
    ) -> None:
        """Prepare Simonyi Telescope for flat-field operations.

        This method performs an end-to-end operation to prepare the MTCS
        components for in dome flat-field. It is mostly used at the end of the
        night to prepare the telescope for flat-field calibration, but can be
        also used during the day.

        The high-level steps are:

        1. Enable all MTCS components (no-op if already enabled).
        2. Enable the M2 balance system.
        3. Close mirror covers, then close the dome shutter.
        4. Park the dome.
        5. Check elevation and raise M1M3 if safe; otherwise fail.
        6. Assert M1M3 force balance system is enabled.
        7. Open mirror covers for calibration.
        8. Disable dome following (if not ignored).
        9. Home both mount axes (with retry logic).
        10. Enable camera cable wrap following.
        11. Enable hexapod compensation mode if not ignored.
        12. Slew to the flat-field target (rotator at 0 deg).
        13. Stop tracking.
        14. Ensure M1M3 is not in engineering mode.

        Parameters
        ----------
        check : `types.SimpleNamespace` or `None`
            Override `self.check` for defining which resources are used.
        homing_attempts : `int`, optional
            Number of attempts to home both axes (default: 10).
        """

        _check = copy.copy(self.check) if check is None else copy.copy(check)

        self.log.info("Enabling all MTCS components.")
        await self.enable()

        await self.enable_m2_balance_system()

        # Safely close the dome shutter: covers first, then shutter.
        await self.close_m1_cover()
        await self.close_dome(force=False)

        await self.park_dome()

        elevation = (
            await self.rem.mtmount.tel_elevation.aget(timeout=self.fast_timeout)
        ).actualPosition

        safe = elevation >= self.m1m3_tel_min_el_to_raise

        if not safe:
            raise RuntimeError(
                f"Telescope elevation (El = {elevation} deg) is below the minimum "
                f"safe elevation to raise M1M3 ({self.m1m3_tel_min_el_to_raise}). "
                "Slew the telescope to a higher elevation using appropriate "
                "safe/reduced-speed motion settings (with M1M3 lowered), then "
                "rerun prepare_for_flatfield."
            )
        else:
            self.log.info("Raising mirror.")
            await self.raise_m1m3()

        self.log.info("Asserting M1M3 force balance system is enabled.")
        await self.assert_m1m3_force_balance_system_enabled()

        await self.open_m1_cover()

        if getattr(_check, self.dome_trajectory_name, False):
            await self.disable_dome_following(check)
        else:
            self.log.warning(
                f"{self.dome_trajectory_name} is ignored; skipping dome following disable."
            )

        await self.home_both_axes(homing_attempts=homing_attempts)

        await self.enable_ccw_following()

        enabled_hexapods = [
            component
            for component in self.compensation_mode_components
            if getattr(_check, component, False)
        ]

        if enabled_hexapods:
            await asyncio.gather(
                *[
                    self.enable_compensation_mode(component)
                    for component in enabled_hexapods
                ]
            )

        await self.point_azel(
            target_name="Flat Field",
            az=self.tel_flat_az,
            el=self.tel_flat_el,
            rot_tel=0.0,
            wait_dome=False,
        )

        await self.stop_tracking()
        await self.ensure_m1m3_not_in_engineering_mode()

    @staticmethod
    def get_critical_components_for_prepare_for_onsky() -> list[str]:
        return ["mtmount", "mtrotator", "mtm1m3", "mtm2", "mtptg"]

    def _assert_critical_components_in_prepare_for_onsky(self) -> None:
        critical = self.get_critical_components_for_prepare_for_onsky()
        for comp in critical:
            if not getattr(self.check, comp, False):
                raise RuntimeError(f"Cannot ignore {comp} for prepare_for_onsky.")

    async def prepare_for_onsky(
        self,
        overrides: dict[str, str] | None = None,
        homing_attempts: int = 10,
        target_az: float | None = None,
        target_el: float | None = None,
        target_rot: float | None = None,
    ) -> None:
        """Prepare Simonyi Telescope for on-sky operations

        This method performs the start-of-night procedure for the MTCS
        components. The high-level steps are:

        1. Assert that all MTCS components are enabled.
        2. Assert that critical components are not ignored.
        3. Stop telescope tracking.
        4. Slew the dome to the target azimuth.
        5. Ensure the M2 balance system is enabled.
        6. Check telescope elevation and raise M1M3 if safe.
        7. Assert M1M3 force balance system is enabled.
        8. Assert M1M3 slew controller flags are enabled (warning if not).
        9. Home both axes of the mount (with retry logic).
        10. Enable camera cable wrap following.
        11. Enable hexapod compensation mode if not ignored.
        12. Slew the telescope to the target azimuth, elevation, and
            rotator position.
        13. Stop tracking.
        14. Ensure mirror covers are closed before opening the dome.
        15. Open the dome shutter.
        16. Open the mirror covers.
        17. Enable dome following if not ignored.
        18. Ensure M1M3 is not in engineering mode.

        Parameters
        ----------
        overrides : dict[str, str] | None, optional
            Dictionary of component overrides, by default None
        homing_attempts : `int`, optional
            Number of attempts to home both axes (default: 10).
        target_az : `float` | None, optional
            Target azimuth for both the dome and telescope, in degrees. If
            `None`, use `self.tel_open_az`.
        target_el : `float` | None, optional
            Target telescope elevation, in degrees. If `None`, use
            `self.tel_open_el`. Must be within the allowed target elevation
            range.
        target_rot : `float` | None, optional
            Target rotator angle in mount physical coordinates, in degrees.
            If `None`, use `self.tel_park_rot`.

        Raises
        ------
        ValueError
            If `target_el` is outside the allowed target elevation range.
        """

        target_az = self.tel_open_az if target_az is None else target_az
        target_el = self.tel_open_el if target_el is None else target_el
        target_rot = self.tel_park_rot if target_rot is None else target_rot

        if target_el < self.tel_operate_mirror_covers_el:
            raise ValueError(
                f"Requested elevation ({target_el} deg) lower than the minimum "
                f"elevation for mirror cover operations ({self.tel_operate_mirror_covers_el} deg). "
                "Choose an elevation above the limit. If the telescope cannot "
                "be moved you might have to postpone this operation."
            )
        if target_el > self.tel_max_el:
            raise ValueError(
                f"Requested elevation ({target_el} deg) higher than the maximum "
                f"operational elevation ({self.tel_max_el} deg). "
                "Choose an elevation below the limit. If the telescope cannot "
                "be moved you might have to postpone this operation."
            )

        await self.assert_all_enabled(
            message="All components need to be enabled for on-sky operations."
        )

        self._assert_critical_components_in_prepare_for_onsky()

        self.log.debug("Stop tracking.")
        await self.stop_tracking()

        if self.check.mtdome:
            self.log.info(f"Slewing dome to target azimuth: {target_az} deg.")
            await self.slew_dome_to(az=target_az)
        else:
            self.log.warning("mtdome is ignored; skipping dome operations.")

        await self.enable_m2_balance_system()

        # Get telescope elevation and raise mirror if it is safe to do so.
        elevation = (
            await self.rem.mtmount.tel_elevation.aget(timeout=self.fast_timeout)
        ).actualPosition

        safe = elevation >= self.m1m3_tel_min_el_to_raise

        if not safe:
            raise RuntimeError(
                f"Telescope elevation (El = {elevation} deg) is below the minimum "
                f"safe elevation to raise M1M3 ({self.m1m3_tel_min_el_to_raise}). "
                "Slew the telescope to a higher elevation using appropriate "
                "safe/reduced-speed motion settings (with M1M3 lowered), then "
                "rerun prepare_for_onsky."
            )
        else:
            self.log.info("Raising mirror.")
            await self.raise_m1m3()

        self.log.info("Asserting M1M3 force balance system is enabled.")
        await self.assert_m1m3_force_balance_system_enabled()

        slew_controller_warnings = await self.assert_m1m3_slew_controller_settings()
        if slew_controller_warnings:
            self.log.warning(
                "Some M1M3 slew controller flags are not enabled. "
                f"Disabled flags: {', '.join(slew_controller_warnings)}. "
                "This may affect slew performance."
            )

        await self.home_both_axes(homing_attempts=homing_attempts)

        self.log.info("Ensuring CCW is following before slewing to target position.")
        await self.enable_ccw_following()

        enabled_hexapods = [
            component
            for component in self.compensation_mode_components
            if getattr(self.check, component, False)
        ]
        if enabled_hexapods:
            self.log.info(
                "Enabling hexapods compensation mode for: "
                f"{', '.join(enabled_hexapods)}."
            )
            await asyncio.gather(
                *[
                    self.enable_compensation_mode(component)
                    for component in enabled_hexapods
                ]
            )

        self.log.info(
            f"Slewing telescope to target position: El={target_el} deg, "
            f"Az={target_az} deg, Rot={target_rot} deg."
        )
        await self.point_azel(
            target_name="Prepare for on-sky",
            az=target_az,
            el=target_el,
            rot_tel=target_rot,
            wait_dome=False,
        )

        self.log.info("Ensuring telescope is not tracking.")
        await self.stop_tracking()

        self.log.info("Ensuring mirror covers are closed before opening the dome.")
        await self.close_m1_cover()

        if self.check.mtdome:
            self.log.info("Opening dome shutter.")
            await self.open_dome_shutter(force=True)
        else:
            self.log.warning("mtdome is ignored; skipping dome shutter operations.")

        self.log.info("Opening mirror covers.")
        await self.open_m1_cover()

        if getattr(self.check, self.dome_trajectory_name):
            self.log.info("Enabling dome following mode.")
            await self.enable_dome_following()
        else:
            self.log.warning(
                f"{self.dome_trajectory_name} is ignored; skipping dome following operations."
            )

        await self.ensure_m1m3_not_in_engineering_mode()

    @staticmethod
    def get_critical_components_for_daytime_checkout(
        check_dome: bool = True,
    ) -> list[str]:
        """Return components that cannot be ignored for daytime checkout.

        Parameters
        ----------
        check_dome : `bool`, optional
            Include the dome components in the returned list.

        Returns
        -------
        critical_components : `list` [`str`]
            Components required for the requested checkout mode.
        """

        critical_components = ["mtmount", "mtrotator", "mtm1m3", "mtm2", "mtptg"]
        if check_dome:
            critical_components.extend(["mtdome", "mtdometrajectory"])
        return critical_components

    def _assert_critical_components_for_daytime_checkout(
        self, check_dome: bool
    ) -> None:
        """Assert that required daytime-checkout components are checked."""

        for component in self.get_critical_components_for_daytime_checkout(
            check_dome=check_dome
        ):
            if not getattr(self.check, component, False):
                raise AssertionError(
                    f"Cannot ignore {component} for the requested daytime checkout."
                )

    async def assert_dome_shutters_closed(self) -> None:
        """Assert that both dome shutter panels report CLOSED.

        Raises
        ------
        AssertionError
            If either shutter panel does not report CLOSED.
        """

        self.rem.mtdome.evt_shutterMotion.flush()
        shutter_state = await self.rem.mtdome.evt_shutterMotion.aget(
            timeout=self.fast_timeout
        )
        shutter_states = [MTDome.MotionState(state) for state in shutter_state.state]
        expected_shutter_states = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]
        if shutter_states != expected_shutter_states:
            raise AssertionError(
                "MTDome shutters must be closed for daytime checkout. "
                f"Reported states: {[state.name for state in shutter_states]}. "
                "Verify the telemetry and physical shutter condition, then take "
                "the necessary action using the approved procedure before "
                "rerunning the checkout."
            )
        self.log.info("Both MTDome shutter panels are closed.")

    async def prepare_for_telescope_and_dome_checkout(
        self,
        check_dome: bool = True,
        homing_attempts: int = 10,
    ) -> list[str]:
        """Prepare telescope and optionally the dome for daytime checkout.

        This method leaves the telescope stopped at the MTCS park position.
        If dome checkout is requested, the dome is unparked, moved to the same
        azimuth, and left following the telescope. Dome shutters are required
        to be closed and are never commanded by this method. The M1 mirror
        covers are kept closed to provide optical protection during
        telescope-only checkout, when the dome shutter state is not checked
        and the shutters may be open.

        The high-level steps are:

        1. Assert that critical components are not ignored.
        2. Assert that all checked MTCS components are enabled. This method
           does not perform CSC summary-state transitions. It defers this
           action to the caller script.
        3. Stop telescope tracking.
        4. Ensure the M2 force-balance system is enabled.
        5. Check the telescope elevation and fail if it is unsafe for
           raising M1M3.
        6. Ensure the mirror covers are closed.
        7. If checking the dome, assert both shutter panels are closed, then
           disable dome following. Otherwise perform a defensive dome-following
           check.
        8. Raise M1M3 and assert its force-balance system is enabled.
        9. Check the M1M3 slew-controller settings, reporting disabled flags
           as warnings.
        10. Home both mount axes with retry logic.
        11. Enable camera cable-wrap following.
        12. Enable compensation mode for each checked hexapod.
        13. Ensure M1M3 is not in engineering mode.
        14. If checking the dome, unpark it.
        15. Slew the telescope independently to the starting position defined
            by ``self.tel_park_az``, ``self.tel_park_el``, and
            ``self.tel_park_rot``, then stop tracking.
        16. If checking the dome, independently slew it to
            ``self.tel_park_az``.
        17. If checking the dome, enable dome following.

        Parameters
        ----------
        check_dome : `bool`, optional
            Prepare and exercise the dome as part of the checkout.
        homing_attempts : `int`, optional
            Number of attempts to home both mount axes.

        Returns
        -------
        slew_controller_warnings : `list` [`str`]
            Names of disabled M1M3 slew-controller settings.

        Raises
        ------
        AssertionError
            If a required component is ignored or the dome shutters are not
            closed.
        RuntimeError
            If the current elevation is too low to safely raise M1M3.
        """

        self.log.info("Asserting required daytime-checkout components are not ignored.")
        self._assert_critical_components_for_daytime_checkout(check_dome=check_dome)

        self.log.info("Asserting all checked MTCS components are enabled.")
        await self.assert_all_enabled(
            message="All checked MTCS CSCs must be enabled for daytime checkout."
        )

        self.log.info("Ensuring telescope tracking is stopped.")
        await self.stop_tracking()

        self.log.info("Ensuring the M2 force-balance system is enabled.")
        await self.enable_m2_balance_system()

        self.log.info("Checking telescope elevation before raising M1M3.")
        elevation = (
            await self.rem.mtmount.tel_elevation.aget(timeout=self.fast_timeout)
        ).actualPosition
        if elevation < self.m1m3_tel_min_el_to_raise:
            raise RuntimeError(
                f"Telescope elevation (El = {elevation} deg) is below the minimum "
                f"safe elevation to raise M1M3 ({self.m1m3_tel_min_el_to_raise} deg). "
                "Move the telescope to a safe elevation using the appropriate "
                "reduced-speed procedure, then rerun the daytime checkout."
            )

        self.log.info("Ensuring M1 mirror covers are closed.")
        await self.close_m1_cover()

        if check_dome:
            self.log.info("Asserting both MTDome shutter panels are closed.")
            await self.assert_dome_shutters_closed()

            self.log.info("Disabling dome following.")
            await self.disable_dome_following()
        else:
            await self.disable_dome_following(only_if_enabled=True)

        self.log.info("Ensuring M1M3 is raised.")
        await self.raise_m1m3()

        self.log.info("Asserting the M1M3 force-balance system is enabled.")
        await self.assert_m1m3_force_balance_system_enabled()

        self.log.info("Asserting the M1M3 slew-controller settings are enabled.")
        slew_controller_warnings = await self.assert_m1m3_slew_controller_settings()
        if slew_controller_warnings:
            self.log.warning(
                "Some M1M3 slew-controller flags are not enabled. "
                f"Disabled flags: {', '.join(slew_controller_warnings)}."
            )

        self.log.info("Ensuring both mount axes are homed.")
        await self.home_both_axes(homing_attempts=homing_attempts)

        self.log.info("Ensuring camera cable-wrap following is enabled.")
        await self.enable_ccw_following()

        enabled_hexapods = [
            component
            for component in self.compensation_mode_components
            if getattr(self.check, component, False)
        ]
        if enabled_hexapods:
            self.log.info(
                "Ensuring compensation mode is enabled for: "
                f"{', '.join(enabled_hexapods)}."
            )
            await asyncio.gather(
                *[
                    self.enable_compensation_mode(component)
                    for component in enabled_hexapods
                ]
            )

        self.log.info("Ensuring M1M3 is not in engineering mode.")
        await self.ensure_m1m3_not_in_engineering_mode()

        if check_dome:
            self.log.info("Ensuring MTDome is unparked.")
            await self.unpark_dome()

        self.log.info(
            "Slewing the telescope to daytime-checkout starting position: "
            f"Az={self.tel_park_az} deg, El={self.tel_park_el} deg, "
            f"Rot={self.tel_park_rot} deg."
        )
        await self.point_azel(
            target_name="CheckoutSetup",
            az=self.tel_park_az,
            el=self.tel_park_el,
            rot_tel=self.tel_park_rot,
            wait_dome=False,
        )
        self.log.info("Ensuring telescope tracking is stopped.")
        await self.stop_tracking()

        if check_dome:
            self.log.info(
                "Slewing MTDome to daytime checkout position: "
                f"{self.tel_park_az} degrees."
            )
            await self.slew_dome_to(az=self.tel_park_az)

            self.log.info("Enabling dome following.")
            await self.enable_dome_following()

        return slew_controller_warnings

    async def set_telescope_and_dome_checkout_final_state(
        self,
        check_dome: bool = True,
    ) -> None:
        """Leave the TMA and MTDome in their daytime-checkout final states.

        The telescope is stopped at the MTCS park position. When dome checkout
        is requested, following is disabled before the final telescope slew
        and the dome is then parked.

        The high-level steps are:

        1. If checking the dome, disable dome following.
        2. Slew the telescope to the final position defined by
           ``self.tel_park_az``, ``self.tel_park_el``, and
           ``self.tel_park_rot`` without waiting for dome synchronization.
        3. Stop telescope tracking.
        4. If checking the dome, park it.
        5. If not checking the dome, perform only an optional defensive
           dome-following check.

        Parameters
        ----------
        check_dome : `bool`, optional
            Finalize the dome checkout by disabling following and parking.
        """

        if check_dome:
            self.log.info("Disabling dome following.")
            await self.disable_dome_following()

        self.log.info(
            f"Slewing telescope to daytime-checkout final position: Az= "
            f"{self.tel_park_az} deg, El={self.tel_park_el} deg, "
            f"Rot={self.tel_park_rot} deg."
        )
        await self.point_azel(
            target_name="CheckoutFinal",
            az=self.tel_park_az,
            el=self.tel_park_el,
            rot_tel=self.tel_park_rot,
            wait_dome=False,
        )
        self.log.info("Ensuring telescope tracking is stopped.")
        await self.stop_tracking()

        if check_dome:
            self.log.info("Parking MTDome.")
            await self.park_dome()
        else:
            await self.disable_dome_following(only_if_enabled=True)

    async def shutdown(self) -> None:
        # TODO: Implement (DM-21336).
        raise NotImplementedError("# TODO: Implement (DM-21336).")

    async def stop_all(self) -> None:
        # TODO: Implement (DM-21336).
        raise NotImplementedError("# TODO: Implement (DM-21336).")

    def flush_offset_events(self) -> None:
        """Abstract method to flush events before and offset is performed."""
        self.rem.mtmount.evt_elevationInPosition.flush()
        self.rem.mtmount.evt_azimuthInPosition.flush()
        self.rem.mtrotator.evt_inPosition.flush()

    async def wait_tracking_stopped(self) -> None:
        """Wait until the mount and rotator reports that they
        have stopped tracking."""
        await asyncio.gather(
            self._wait_mtmount_azimuth_tracking_stopped(),
            self._wait_mtmount_elevation_tracking_stopped(),
            self._wait_mtrotator_stationary(),
        )

    async def _wait_mtmount_azimuth_tracking_stopped(self) -> None:
        """Wait until the mount reports that tracking stopped."""

        self.rem.mtmount.evt_azimuthMotionState.flush()
        azimuth_motion_state = MTMount.AxisMotionState(
            (
                await self.rem.mtmount.evt_azimuthMotionState.aget(
                    timeout=self.fast_timeout
                )
            ).state
        )

        while azimuth_motion_state != MTMount.AxisMotionState.STOPPED:
            self.log.debug(
                f"Current azimuth motion state {azimuth_motion_state.name}; "
                "waiting until reported as STOPPED."
            )
            azimuth_motion_state = MTMount.AxisMotionState(
                (
                    await self.rem.mtmount.evt_azimuthMotionState.next(
                        flush=False, timeout=self.long_timeout
                    )
                ).state
            )

        self.log.debug("Azimuth axis stopped.")

    async def _wait_mtmount_elevation_tracking_stopped(self) -> None:
        """Wait until the mount reports that tracking stopped."""
        self.rem.mtmount.evt_elevationMotionState.flush()
        elevation_motion_state = MTMount.AxisMotionState(
            (
                await self.rem.mtmount.evt_elevationMotionState.aget(
                    timeout=self.fast_timeout
                )
            ).state
        )

        while elevation_motion_state != MTMount.AxisMotionState.STOPPED:
            self.log.debug(
                f"Current elevation motion state {elevation_motion_state.name}; "
                "waiting until reported as STOPPED."
            )
            elevation_motion_state = MTMount.AxisMotionState(
                (
                    await self.rem.mtmount.evt_elevationMotionState.next(
                        flush=False, timeout=self.long_timeout
                    )
                ).state
            )
        self.log.debug("Elevation axis stopped.")

    async def _wait_mtrotator_stationary(self) -> None:
        """Wait until the rotator reports as stationary."""

        self.rem.mtrotator.evt_controllerState.flush()

        mtrotator_state = MTRotator.EnabledSubstate(
            (
                await self.rem.mtrotator.evt_controllerState.aget(
                    timeout=self.fast_timeout
                )
            ).enabledSubstate
        )

        while mtrotator_state != MTRotator.EnabledSubstate.STATIONARY:
            self.log.debug(
                f"MTRotator substate: {mtrotator_state.name}; "
                "waiting until reported as STATIONARY."
            )
            mtrotator_state = MTRotator.EnabledSubstate(
                (
                    await self.rem.mtrotator.evt_controllerState.next(
                        flush=False, timeout=self.long_timeout
                    )
                ).enabledSubstate
            )
        self.log.debug("Rotator stationary.")

    async def offset_done(self) -> None:
        """Wait for offset events."""
        await asyncio.gather(
            self.wait_for_mtmount_inposition(timeout=self.tel_settle_time),
            self.wait_for_rotator_inposition(timeout=self.long_long_timeout),
        )

    async def get_bore_sight_angle(self) -> float:
        """Get the instrument bore sight angle with respect to the telescope
        axis.
        """

        rotation_data = await self.rem.mtrotator.tel_rotation.aget(
            timeout=self.fast_timeout
        )

        return rotation_data.actualPosition + 90

    async def raise_m1m3(self) -> None:
        """Raise M1M3."""
        await self._execute_m1m3_detailed_state_change(
            execute_command=self._handle_raise_m1m3,
            initial_detailed_states={
                MTM1M3.DetailedStates.PARKED,
                MTM1M3.DetailedStates.PARKEDENGINEERING,
            },
            final_detailed_states={
                MTM1M3.DetailedStates.ACTIVE,
                MTM1M3.DetailedStates.ACTIVEENGINEERING,
            },
        )

    async def lower_m1m3(self) -> None:
        """Lower M1M3."""
        await self._execute_m1m3_detailed_state_change(
            execute_command=self._handle_lower_m1m3,
            initial_detailed_states={
                MTM1M3.DetailedStates.ACTIVE,
                MTM1M3.DetailedStates.ACTIVEENGINEERING,
            },
            final_detailed_states={
                MTM1M3.DetailedStates.PARKED,
                MTM1M3.DetailedStates.PARKEDENGINEERING,
            },
        )

    async def abort_raise_m1m3(self) -> None:
        """Abort a raise m1m3 operation."""
        await self._execute_m1m3_detailed_state_change(
            execute_command=self._handle_abort_raise_m1m3,
            initial_detailed_states={
                MTM1M3.DetailedStates.RAISING,
                MTM1M3.DetailedStates.RAISINGENGINEERING,
            },
            final_detailed_states={
                MTM1M3.DetailedStates.PARKED,
                MTM1M3.DetailedStates.PARKEDENGINEERING,
            },
        )

    async def assert_m1m3_detailed_state(
        self, detailed_states: set[MTM1M3.DetailedStates]
    ) -> None:
        """Assert that M1M3 detailed state is one of the input set."""

        m1m3_detailed_state = MTM1M3.DetailedStates(
            (
                await self.rem.mtm1m3.evt_detailedState.aget(timeout=self.fast_timeout)
            ).detailedState
        )

        assert (
            m1m3_detailed_state in detailed_states
        ), f"Current M1M3 detailed state {m1m3_detailed_state!r}, "
        f"expected one of {[ds.name for ds in detailed_states]}."

    async def _execute_m1m3_detailed_state_change(
        self,
        execute_command: typing.Callable[[], typing.Awaitable],
        initial_detailed_states: typing.Set[enum.IntEnum],
        final_detailed_states: typing.Set[enum.IntEnum],
    ) -> None:
        """Execute a command that causes M1M3 detailed state to change and
        handle detailed state changes.

        Parameters
        ----------
        execute_command : awaitable
            An awaitable object (coroutine or task) that will cause m1m3
            detailed state to change.
        initial_detailed_states : `set` of `MTM1M3.DetailedStates`
            The expected initial detailed state.
        final_detailed_states : `set` of `MTM1M3.DetailedStates`
            The expected final detailed state.
        """
        m1m3_detailed_state = await self.rem.mtm1m3.evt_detailedState.aget(
            timeout=self.fast_timeout
        )

        if m1m3_detailed_state.detailedState in initial_detailed_states:
            self.log.debug(
                f"M1M3 current detailed state {initial_detailed_states!r}, executing command..."
            )
            await execute_command()
        elif m1m3_detailed_state.detailedState in final_detailed_states:
            self.log.info(
                f"M1M3 current detailed state {final_detailed_states!r}. Nothing to do."
            )
        else:
            raise RuntimeError(
                f"M1M3 detailed state is {MTM1M3.DetailedStates(m1m3_detailed_state.detailedState)!r}, "
                f"expected {initial_detailed_states!r}. "
                "Cannot execute command."
            )

    async def _handle_raise_m1m3(self) -> None:
        """Handle raising m1m3."""
        self.rem.mtm1m3.evt_detailedState.flush()

        # xml 9/10 compatibility
        try:
            if hasattr(self.rem.mtm1m3.cmd_raiseM1M3.DataType(), "raiseM1M3"):
                await self.rem.mtm1m3.cmd_raiseM1M3.set_start(
                    raiseM1M3=True, timeout=self.long_timeout
                )
            else:
                await self.rem.mtm1m3.cmd_raiseM1M3.set_start(timeout=self.long_timeout)

        except asyncio.TimeoutError:
            self.log.warning(
                "Raise M1M3 command timed out. Continuing to inspect detailed state."
            )

        await self._handle_m1m3_detailed_state(
            expected_m1m3_detailed_state={
                MTM1M3.DetailedStates.ACTIVE,
                MTM1M3.DetailedStates.ACTIVEENGINEERING,
            },
            unexpected_m1m3_detailed_states={
                MTM1M3.DetailedStates.LOWERING,
            },
        )

    async def _handle_lower_m1m3(self) -> None:
        """Handle lowering m1m3."""
        self.rem.mtm1m3.evt_detailedState.flush()

        try:
            # xml 9/10 compatibility
            if hasattr(self.rem.mtm1m3.cmd_lowerM1M3.DataType(), "lowerM1M3"):
                await self.rem.mtm1m3.cmd_lowerM1M3.set_start(
                    lowerM1M3=True, timeout=self.long_timeout
                )
            else:
                await self.rem.mtm1m3.cmd_lowerM1M3.set_start(timeout=self.long_timeout)
        except asyncio.TimeoutError:
            self.log.warning(
                "Lower M1M3 command timed out. Continuing to inspect detailed state."
            )

        await self._handle_m1m3_detailed_state(
            expected_m1m3_detailed_state={
                MTM1M3.DetailedStates.PARKED,
                MTM1M3.DetailedStates.PARKEDENGINEERING,
            },
            unexpected_m1m3_detailed_states=set(),
        )

    async def _handle_abort_raise_m1m3(self) -> None:
        """Handle running the abort raise m1m3 command."""
        await self.rem.mtm1m3.cmd_abortRaiseM1M3.start(timeout=self.long_timeout)

        await self._handle_m1m3_detailed_state(
            expected_m1m3_detailed_state={
                MTM1M3.DetailedStates.PARKED,
                MTM1M3.DetailedStates.PARKEDENGINEERING,
            },
            unexpected_m1m3_detailed_states=set(),
        )

    async def _handle_m1m3_detailed_state(
        self,
        expected_m1m3_detailed_state: set[enum.IntEnum],
        unexpected_m1m3_detailed_states: set[enum.IntEnum],
    ) -> None:
        """Handle m1m3 detailed state.

        Parameters
        ----------
        expected_m1m3_detailed_state : `set` of `MTM1M3.DetailedStates`
            Expected m1m3 detailed state.
        unexpected_m1m3_detailed_states : `set` of `MTM1M3.DetailedStates`
            List of unexpected detailed state. If M1M3 transition to any of
            these states, raise an exception.
        """

        m1m3_raise_check_tasks = [
            asyncio.create_task(
                self._wait_for_mtm1m3_detailed_state(
                    expected_m1m3_detailed_state=expected_m1m3_detailed_state,
                    unexpected_m1m3_detailed_states=unexpected_m1m3_detailed_states,
                    timeout=self.m1m3_raise_timeout,
                )
            ),
            asyncio.create_task(
                self.check_component_state("mtm1m3", salobj.State.ENABLED)
            ),
        ]
        await self.process_as_completed(m1m3_raise_check_tasks)

    async def _wait_for_mtm1m3_detailed_state(
        self,
        expected_m1m3_detailed_state: set[enum.IntEnum],
        unexpected_m1m3_detailed_states: typing.Set[enum.IntEnum],
        timeout: float,
    ) -> None:
        """Wait for a specified m1m3 detailed state.

        Parameters
        ----------
        expected_m1m3_detailed_state : `set`[ `MTM1M3.DetailedStates` ]
            Expected m1m3 detailed state.
        unexpected_m1m3_detailed_states : `set`[ `MTM1M3.DetailedStates` ]
            List of unexpected detailed state. If M1M3 transition to any of
            these states, raise an exception.
        timeout : `float`
            How long to wait for (in seconds).

        Raises
        ------
        RuntimeError
            If detailed state is not reached in specified timeout.
            If detailed state transition to one of the
            `unexpected_m1m3_detailed_states`.
        """
        m1m3_detailed_state = await self.rem.mtm1m3.evt_detailedState.aget(
            timeout=self.long_timeout
        )
        while m1m3_detailed_state.detailedState not in expected_m1m3_detailed_state:
            m1m3_detailed_state = await self.rem.mtm1m3.evt_detailedState.next(
                flush=False, timeout=timeout
            )
            if m1m3_detailed_state.detailedState in unexpected_m1m3_detailed_states:
                raise RuntimeError(
                    f"M1M3 transitioned to unexpected detailed state {m1m3_detailed_state.detailedState!r}."
                )
            self.log.debug(f"M1M3 detailed state {m1m3_detailed_state.detailedState!r}")

    async def _wait_hard_point_test_ok(self, hp: int) -> None:
        """Wait until the hard point test for the specified hard point
        finishes.

        Parameters
        ----------
        hp : `int`
            Index of the hard point (starting from 1).

        Raises
        ------
        RuntimeError
            If the hp test failed.
        """

        self.log.info("Checking if the hard point breakaway test has passed.")

        timer_task = asyncio.create_task(
            asyncio.sleep(self.timeout_hardpoint_test_status)
        )
        while not timer_task.done():
            hp_test_state = MTM1M3.HardpointTest(
                (
                    await self.rem.mtm1m3.evt_hardpointTestStatus.aget(
                        timeout=self.timeout_hardpoint_test_status
                    )
                ).testState[hp - 1]
            )

            if hp_test_state == MTM1M3.HardpointTest.FAILED:
                raise RuntimeError(f"Hard point {hp} test FAILED.")
            elif hp_test_state == MTM1M3.HardpointTest.PASSED:
                self.log.info(f"Hard point {hp} test PASSED.")
                return
            else:
                self.log.info(f"Hard point {hp} test state: {hp_test_state!r}.")

            try:
                await self.rem.mtm1m3.evt_heartbeat.next(
                    flush=True, timeout=self.timeout_hardpoint_test_status
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"No heartbeat received from M1M3 in the last {self.timeout_hardpoint_test_status}s"
                    " while waiting for hard point data information. Check CSC liveliness."
                )

    async def _wait_bump_test_ok(
        self,
        actuator_id: int,
        primary: bool,
        secondary: bool,
        test_started: float,
    ) -> None:
        """Wait until the bump test for the specified actuator finishes.

        Parameters
        ----------
        actuator_id : `int`
            Actuator id.
        primary : `bool`
            Wait for primary (z-axis) test to finish.
        secondary : `bool`
            Wait for secondary (xy-axis) test to finish.
        test_started : `float`
            Timestamp for when the test started.
        """

        # Determine failure states based on the XML version
        if hasattr(MTM1M3.BumpTest, "FAILED"):
            # Old XML version
            FAILED_STATES = {MTM1M3.BumpTest.FAILED}
        else:
            # New XML version with granular failure states
            FAILED_STATES = {
                MTM1M3.BumpTest.FAILED_TIMEOUT,
                MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT,
                MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_UNDERSHOOT,
                MTM1M3.BumpTest.FAILED_TESTEDNEGATIVE_OVERSHOOT,
                MTM1M3.BumpTest.FAILED_TESTEDNEGATIVE_UNDERSHOOT,
                MTM1M3.BumpTest.FAILED_NONTESTEDPROBLEM,
            }

        while True:
            await self.rem.mtm1m3.evt_heartbeat.next(
                flush=True, timeout=self.fast_timeout
            )
            bump_test_status = (
                await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget(
                    timeout=self.long_timeout
                )
            )
            if bump_test_status.private_sndStamp < test_started:
                continue

            (
                primary_status,
                secondary_status,
            ) = self._extract_bump_test_status_info(
                actuator_id=actuator_id,
                status=bump_test_status,
            )

            done = (primary_status == MTM1M3.BumpTest.PASSED if primary else True) and (
                secondary_status == MTM1M3.BumpTest.PASSED if secondary else True
            )

            if done:
                self.log.info(
                    f"Bump test for actuator {actuator_id} completed: "
                    f"{primary_status!r}[{primary}], {secondary_status!r}[{secondary}]"
                )
                return
            elif primary and not secondary and primary_status in FAILED_STATES:
                raise RuntimeError(
                    f"Primary bump test failed for actuator {actuator_id} with status {primary_status!r}."
                )
            elif secondary and secondary_status in FAILED_STATES:
                primary_report = (
                    f"Primary bump test failed for actuator {actuator_id} with status {primary_status!r}. "
                    if primary and primary_status in FAILED_STATES
                    else ""
                )
                raise RuntimeError(
                    f"{primary_report}Secondary bump test failed for "
                    f"actuator {actuator_id} with status {secondary_status!r}."
                )
            else:
                self.log.debug(
                    f"Actuator {actuator_id} bump test status: "
                    f"{primary_status!r}[{primary}], {secondary_status!r}[{secondary}]"
                )

    def is_actuator_in_testing_state(
        self, actuator_data: ForceActuatorData, bump_test_status: salobj.BaseDdsDataType
    ) -> bool:
        (
            primary_status,
            secondary_status,
        ) = self._extract_bump_test_status_info(
            actuator_id=actuator_data.actuator_id,
            status=bump_test_status,
        )
        return (
            primary_status in self.m1m3_bump_test_testing_states
            or secondary_status in self.m1m3_bump_test_testing_states
        )

    async def wait_m1m3_actuator_in_testing_state(
        self, actuator: ForceActuatorData
    ) -> None:
        """Wait until the specified actuator enters testing state.

        Parameters
        ----------
        actuator : `ForceActuatorData`
            Metadata about the actuator to wait for.
        """
        self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush()

        bump_test_status = await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget(
            timeout=self.long_timeout
        )

        (
            primary_status,
            secondary_status,
        ) = self._extract_bump_test_status_info(
            actuator_id=actuator.actuator_id,
            status=bump_test_status,
        )

        self.log.info(
            f"Waiting for {actuator=} to be in testing state. "
            f"Current state: {primary_status=} {secondary_status=}."
        )

        while not self.is_actuator_in_testing_state(actuator, bump_test_status):
            bump_test_status = (
                await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.next(
                    flush=False, timeout=self.long_timeout
                )
            )
            (
                primary_status,
                secondary_status,
            ) = self._extract_bump_test_status_info(
                actuator_id=actuator.actuator_id,
                status=bump_test_status,
            )

            self.log.info(
                f"Waiting for {actuator=} to be in testing state. "
                f"Current state: {primary_status=} {secondary_status=}."
            )

    async def get_m1m3_actuator_to_test(
        self, actuators_to_test: list[int]
    ) -> typing.AsyncGenerator[ForceActuatorData, None]:
        """Given a list of m1m3 actuator to test, generate a list of actuator
        that can be tested concurrently.

        Yields
        ------
        `int`
            Id of the next suitable M1M3 actuator to test.
        """

        bump_test_minimal_distance = (
            await self.rem.mtm1m3.evt_forceActuatorSettings.aget(
                timeout=self.fast_timeout
            )
        ).bumpTestMinimalDistance

        force_actuators_data_to_test = [
            force_actuator_from_id(actuator_id) for actuator_id in actuators_to_test
        ]

        skipped_actuators = 0

        m1m3_actuators = [
            force_actuator_from_id(actuator_id)
            for actuator_id in self.get_m1m3_actuator_ids()
        ]

        while force_actuators_data_to_test:
            selected_force_actuator = force_actuators_data_to_test.pop(0)
            bump_test_status = (
                await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget(
                    timeout=self.long_timeout
                )
            )
            if (
                force_actuators_data_to_test
                and skipped_actuators % len(force_actuators_data_to_test) == 0
            ):
                try:
                    bump_test_status = (
                        await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.next(
                            flush=True,
                            timeout=self.fast_timeout,
                        )
                    )
                except asyncio.TimeoutError:
                    self.log.debug(
                        "No new force actuator bumpt test data. Using latest value."
                    )
            else:
                await asyncio.sleep(0.1)

            if self.is_actuator_in_testing_state(
                selected_force_actuator, bump_test_status
            ):
                self.log.info(
                    f"Selected force actuator {selected_force_actuator} already in testing state. "
                    "Skipping..."
                )
                skipped_actuators += 1
                continue

            distances_to_testing_actuators = [
                selected_force_actuator.distance(force_actuator_data)
                for force_actuator_data in m1m3_actuators
                if self.is_actuator_in_testing_state(
                    force_actuator_data, bump_test_status
                )
            ]
            if (
                not distances_to_testing_actuators
                or min(distances_to_testing_actuators) > bump_test_minimal_distance
            ):
                distance_log = (
                    (
                        f" Closest testing actuator distance = {min(distances_to_testing_actuators)}, "
                        f"minimum distance {bump_test_minimal_distance}."
                    )
                    if distances_to_testing_actuators
                    else " No tests running."
                )
                self.log.info(
                    f"Selected {selected_force_actuator} actuator to test."
                    f"{distance_log}"
                )
                skipped_actuators = 0
                yield selected_force_actuator
            else:
                self.log.debug(
                    f"Actuator {selected_force_actuator} too close to a testing actuator. "
                    "Putting it back in the queue and selecting another one."
                )
                force_actuators_data_to_test.append(selected_force_actuator)
                skipped_actuators += 1

    async def _wait_m2_bump_test_ok(self, actuator: int) -> None:
        """Wait until the bump test for the specified M2 actuator finishes.

        Parameters
        ----------
        actuator : `int`
            Actuator index.

        Raises
        ------
        RuntimeError
            If the bump test failed.
        """

        # Determine failure states based on the XML version
        if hasattr(MTM2.BumpTest, "FAILED"):
            # Old XML version
            FAILED_STATES = {MTM2.BumpTest.FAILED}
        else:
            # New XML version with granular failure states
            FAILED_STATES = {
                MTM2.BumpTest.FAILED_TIMEOUT,
                MTM2.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT,
                MTM2.BumpTest.FAILED_TESTEDPOSITIVE_UNDERSHOOT,
                MTM2.BumpTest.FAILED_TESTEDNEGATIVE_OVERSHOOT,
                MTM2.BumpTest.FAILED_TESTEDNEGATIVE_UNDERSHOOT,
                MTM2.BumpTest.FAILED_NONTESTEDPROBLEM,
            }

        while True:
            bump_test_status = await self.rem.mtm2.evt_actuatorBumpTestStatus.next(
                flush=False, timeout=self.long_timeout
            )

            if bump_test_status.actuator != actuator:
                raise RuntimeError(f"No status found for actuator {actuator}")

            if bump_test_status.status == MTM2.BumpTest.PASSED:
                self.log.info(f"Bump test for actuator {actuator} passed.")
                return
            elif bump_test_status.status in FAILED_STATES:
                raise RuntimeError(
                    f"Bump test for actuator {actuator} failed with status {bump_test_status.status!r}."
                )
            else:
                self.log.info(
                    f"Actuator {actuator} bump test status: {bump_test_status.status}"
                )

    async def enable_m1m3_balance_system(self) -> None:
        """Enable m1m3 balance system."""

        cmd = self.rem.mtm1m3.cmd_enableHardpointCorrections
        enable = True

        await self._handle_m1m3_hardpoint_correction_command(cmd, enable)

    async def disable_m1m3_balance_system(self) -> None:
        """Disable m1m3 balance system."""

        cmd = self.rem.mtm1m3.cmd_disableHardpointCorrections
        enable = False

        await self._handle_m1m3_hardpoint_correction_command(cmd, enable)

    async def assert_m1m3_force_balance_system_enabled(self) -> None:
        """Assert that the M1M3 force balance system is enabled.

        This method checks the current state of the M1M3 force balance system
        (hardpoint corrections) and raises an error if it is not enabled.

        Raises
        ------
        RuntimeError
            If the force balance system is not enabled.
        """
        force_actuator_state = await self.rem.mtm1m3.evt_forceControllerState.aget(
            timeout=self.fast_timeout
        )

        if not force_actuator_state.balanceForcesApplied:
            raise RuntimeError(
                "M1M3 force balance system is not enabled.\n"
                "The force balance system should be automatically enabled when "
                "the mirror is raised.\n"
                "Please check the M1M3 CSC for errors."
            )

        self.log.info("M1M3 force balance system is enabled.")

    async def assert_m1m3_slew_controller_settings(self) -> list[str]:
        """Assert that all M1M3 slew controller flags are enabled.

        This method checks the current state of the M1M3 slew controller
        settings and returns a list of warning messages for any flags that
        are not enabled.

        Returns
        -------
        list of str
            List of warning messages for flags that are not enabled.
            Empty list if all flags are enabled.
        """
        settings = await self.get_m1m3_slew_controller_settings()

        # Build status summary for all flags
        status_items = [
            f"{flag_name}: {enabled}" for flag_name, enabled in settings.items()
        ]
        status_summary = " | ".join(status_items)

        warnings = []
        for flag_name, enabled in settings.items():
            if not enabled:
                warnings.append(flag_name)

        if warnings:
            self.log.warning(f"M1M3 slew controller flags status: {status_summary}")
        else:
            self.log.info(
                f"All M1M3 slew controller flags are enabled: {status_summary}"
            )

        return warnings

    async def _handle_m1m3_hardpoint_correction_command(
        self, cmd: salobj.topics.RemoteCommand, enable: bool
    ) -> None:
        """Handle running enable/disable m1m3 hardpoint correction commands.

        Parameters
        ----------
        cmd : `salobj.topics.RemoteCommand`
            The command to execute.

        enable : `bool`
            Is the command to enable or disable hard point corrections?
        """
        force_actuator_state = await self.rem.mtm1m3.evt_forceControllerState.aget(
            timeout=self.fast_timeout
        )

        if force_actuator_state.balanceForcesApplied != enable:
            self.log.debug(
                f"Force balance state is {force_actuator_state.balanceForcesApplied}, "
                f"desired state is {enable}. "
                "Executing command."
            )

            self.rem.mtm1m3.evt_forceControllerState.flush()
            try:
                await cmd.start(
                    timeout=self.long_timeout,
                )
            except (asyncio.TimeoutError, salobj.base.AckTimeoutError):
                self.log.warning("Command timed out, continuing.")
            self.log.info("Waiting for force balance system to settle.")
            await self._wait_force_balance_system_state(enable=enable)
            await asyncio.sleep(self.m1m3_settle_time)
        else:
            self.log.warning(
                f"Hardpoint corrections already in desired state ({enable=}). Nothing to do."
            )

    async def _wait_force_balance_system_state(self, enable: bool) -> None:
        """Wait for the M1M3 force balance system to arrive at the desired
        enable/disabled state.

        Parameters
        ----------
        enable : `bool`
            Wait for the balance system to be enable (True) or disabled
            (False)?

        Raises
        ------
        RuntimeError:
            If force actuator system times out.
        """
        force_actuator_state = await self.rem.mtm1m3.evt_forceControllerState.aget(
            timeout=self.fast_timeout
        )

        desired_state = "enable" if enable else "disable"

        while force_actuator_state.balanceForcesApplied != enable:
            try:
                force_actuator_state = (
                    await self.rem.mtm1m3.evt_forceControllerState.next(
                        flush=False, timeout=self.long_long_timeout
                    )
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"Force balance systems did not {desired_state} in {self.long_long_timeout}s. "
                    "Check M1M3 component for errors."
                )
            self.log.debug(
                f"Force actuator state: {force_actuator_state.balanceForcesApplied}."
            )

    async def wait_m1m3_force_balance_system(self, timeout: float) -> None:
        """Wait for m1m3 force balance system to stabilize.

        Parameters
        ----------
        timeout : `float`
            How long to wait before timing out (in seconds).
        """

        applied_balance_forces_last = await self.get_m1m3_applied_balance_forces()

        if applied_balance_forces_last.forceMagnitude == 0.0:
            self.log.warning(
                "Force magnitude is zero. If force balance system is off this operation will fail. "
                f"Waiting {self.fast_timeout}s before proceeding."
            )
            await asyncio.sleep(self.fast_timeout)

        timer_task: asyncio.Task = asyncio.create_task(asyncio.sleep(timeout))

        while not timer_task.done():
            applied_balance_forces_new = await self.next_m1m3_applied_balance_forces(
                flush=True
            )

            if applied_balance_forces_new.forceMagnitude == 0.0:
                raise RuntimeError(
                    "Force magnitude is zero. Enable force balance system before "
                    "waiting for system to stabilize."
                )
            self.log.debug(
                f"Force magnitude: {applied_balance_forces_new.forceMagnitude}N"
            )
            if (
                abs(
                    applied_balance_forces_new.forceMagnitude
                    - applied_balance_forces_last.forceMagnitude
                )
                < self.m1m3_force_magnitude_stable_tolerance
            ):
                self.log.info("Change in force balance inside tolerance.")
                break
            applied_balance_forces_last = applied_balance_forces_new

        if not timer_task:
            timer_task.cancel()

    async def reset_m1m3_forces(self) -> None:
        """Reset M1M3 forces."""

        await self.rem.mtm1m3.cmd_clearActiveOpticForces.start(
            timeout=self.long_timeout
        )

    async def enter_m1m3_engineering_mode(self) -> None:
        """Enter M1M3 engineering mode."""

        if not await self.is_m1m3_in_engineering_mode():
            self.log.info("Entering m1m3 engineering mode.")
            try:
                await self.rem.mtm1m3.cmd_enterEngineering.start(
                    timeout=self.long_timeout
                )
            except asyncio.TimeoutError:
                # TODO (DM-39458): Remove this workaround.
                # This command was timing out frequently even though it is
                # completing successfully. I will implement this workaround
                # here while we investigate the problem. Note that it will
                # still check that the m1m3 transitioned to the expected state
                # afterwards.
                self.log.warning(
                    "Timeout waiting for ack for enter engineering command. Continuing..."
                )

            await self._wait_for_mtm1m3_detailed_state(
                expected_m1m3_detailed_state=self.m1m3_engineering_states,
                unexpected_m1m3_detailed_states=set(),
                timeout=self.long_timeout,
            )
        else:
            self.log.warning("M1M3 already in engineering mode.")

    async def exit_m1m3_engineering_mode(self) -> None:
        """Exit M1M3 engineering mode."""

        if await self.is_m1m3_in_engineering_mode():
            self.log.info("Exiting m1m3 engineering mode.")
            await self.rem.mtm1m3.cmd_exitEngineering.start(timeout=self.long_timeout)
            m1m3_engineering_states = self.m1m3_engineering_states
            expected_states = {
                detailed_state
                for detailed_state in MTM1M3.DetailedStates
                if detailed_state not in m1m3_engineering_states
            }
            await self._wait_for_mtm1m3_detailed_state(
                expected_m1m3_detailed_state=expected_states,
                unexpected_m1m3_detailed_states=set(),
                timeout=self.long_timeout,
            )
        else:
            self.log.warning("M1M3 not in engineering mode.")

    async def ensure_m1m3_not_in_engineering_mode(self) -> None:
        """Ensure M1M3 is not in engineering mode.

        If M1M3 is in engineering mode, this method will exit engineering mode.
        If M1M3 is not in engineering mode, this method does nothing.
        """
        self.log.info("Ensuring M1M3 is not in engineering mode.")
        if await self.is_m1m3_in_engineering_mode():
            self.log.warning("M1M3 is in engineering mode. Exiting engineering mode.")
            await self.exit_m1m3_engineering_mode()
        else:
            self.log.debug("M1M3 is not in engineering mode. Nothing to do.")

    @contextlib.asynccontextmanager
    async def m1m3_in_engineering_mode(self) -> typing.AsyncIterator[None]:
        """Context manager to ensure m1m3 enters and exists engineering
        mode before/after an operation.

        If M1M3 is in engineering mode before, this context manager is a
        nop, e.g. it will leave M1M3 in engineering mode afterwards.
        """
        try:
            m1m3_in_engineering_mode_before = await self.is_m1m3_in_engineering_mode()
            await self.enter_m1m3_engineering_mode()
            yield
        finally:
            if not m1m3_in_engineering_mode_before:
                await self.exit_m1m3_engineering_mode()

    async def run_m1m3_hard_point_test(self, hp: int) -> None:
        """Test an M1M3 hard point.

        Parameters
        ----------
        hp : `int`
            Id of the hard point to test (start at 1).
        """

        self.rem.mtm1m3.evt_hardpointTestStatus.flush()

        await self.rem.mtm1m3.cmd_testHardpoint.set_start(
            hardpointActuator=hp,
            timeout=self.long_timeout,
        )

        try:
            await self._wait_hard_point_test_ok(hp=hp)
        except asyncio.TimeoutError:
            raise RuntimeError("Timeout waiting for hardpoint test.")

    async def stop_m1m3_hard_point_test(self, hp: int) -> None:
        """Interrupt hard point test.

        Parameters
        ----------
        hp : `int`
            Id of the hard point for which the test is to be interrupted
            (start at 1).
        """

        await self.rem.mtm1m3.cmd_killHardpointTest.set_start(
            hardpointActuator=hp,
            timeout=self.long_timeout,
        )

    async def run_m1m3_actuator_bump_test(
        self,
        actuator_id: int,
        primary: bool = True,
        secondary: bool = False,
    ) -> None:
        """M1M3 actuator bump test.

        Parameters
        ----------
        actuator_id : `int`
            Id of the actuator.
        primary : `bool`, optional
            Test primary (z) actuator (default=True)?
        secondary : `bool`, optional
            Test secondary (x/y) actuators (default=False)?
        """

        self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush()
        ackcmd = await self.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start(
            actuatorId=actuator_id,
            testPrimary=primary,
            testSecondary=secondary,
            timeout=self.long_timeout,
        )

        await asyncio.wait_for(
            self._wait_bump_test_ok(
                actuator_id=actuator_id,
                primary=primary,
                secondary=secondary,
                test_started=ackcmd.private_sndStamp,
            ),
            timeout=self.long_long_timeout,
        )

    async def stop_m1m3_bump_test(self) -> None:
        """Stop bump test."""

        await self.rem.mtm1m3.cmd_killForceActuatorBumpTest.start(
            timeout=self.long_timeout,
        )

    async def get_m1m3_bump_test_status(
        self, actuator_id: int
    ) -> tuple[MTM1M3.BumpTest, MTM1M3.BumpTest | None]:
        """Get latest m1m3 bump test status.

        Parameters
        ----------
        actuator_id : `int`
            Id of the actuator.

        Returns
        -------
        primary_status : `MTM1M3.BumpTest`
            Status of the primary (z-axis) test.
        secondary_status : `MTM1M3.BumpTest` | None
            Status of the secondary (xy-axis) test.
        """
        status = await self.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget(
            timeout=self.fast_timeout
        )

        return self._extract_bump_test_status_info(actuator_id, status)

    def _extract_bump_test_status_info(
        self,
        actuator_id: int,
        status: salobj.BaseDdsDataType,
    ) -> tuple[MTM1M3.BumpTest, MTM1M3.BumpTest | None]:
        """Extract the bump status information from the
        forceActuatorBumpTestStatus event.

        Parameters
        ----------
        actuator_id : `int`
            Id of the actuator.
        status : `salobj.BaseDdsDataType`
            M1M3 forceActuatorBumpTestStatus event sample to extract
            information from.

        Returns
        -------
        primary_status : `MTM1M3.BumpTest`
            Status of the primary (z-axis) test.
        secondary_status : `MTM1M3.BumpTest` | None
            Status of the secondary (xy-axis) test.
        """

        actuator_index = self.get_m1m3_actuator_index(actuator_id)
        primary_status = MTM1M3.BumpTest(status.primaryTest[actuator_index])

        secondary_status = None

        if actuator_id in self.get_m1m3_actuator_secondary_ids():
            actuator_sindex = self.get_m1m3_actuator_secondary_index(actuator_id)
            secondary_status = MTM1M3.BumpTest(status.secondaryTest[actuator_sindex])

        return primary_status, secondary_status

    def get_m1m3_actuator_index(self, actuator_id: int) -> int:
        """Convert from actuator_id into actuator index using M1M3 FATable.

        Parameters
        ----------
        actuator_id : `int`
            Actuator id.

        Returns
        -------
        actuator_index : `int`
            Array index of actuator.

        Raises
        ------
        RuntimeError
            If `actuator_id` is not valid.

        See Also
        --------
        get_m1m3_actuator_secondary_index: Get m1m3 actuator secondary index
            from actuator secondary id.
        """

        if actuator_id not in self._m1m3_actuator_id_index_table:
            raise RuntimeError(f"Invalid actuator id: {actuator_id}.")

        return self._m1m3_actuator_id_index_table[actuator_id]

    def get_m1m3_actuator_secondary_index(self, actuator_id: int) -> int:
        """Convert from actuator_id into actuator secondary index using M1M3
        FATable.

        Parameters
        ----------
        actuator_id : `int`
            Actuator id.

        Returns
        -------
        actuator_index : `int`
            Secondary array index of actuator.

        Raises
        ------
        RuntimeError
            If `actuator_id` is not valid.

        See Also
        --------
        get_m1m3_actuator_index: Get m1m3 actuator index from actuator id.
        """

        if actuator_id not in self._m1m3_actuator_id_sindex_table:
            raise RuntimeError(f"Invalid secondary actuator id: {actuator_id}.")

        return self._m1m3_actuator_id_sindex_table[actuator_id]

    def get_m1m3_actuator_ids(self) -> list[int]:
        """Get a list of the M1M3 actuator ids.

        Returns
        -------
        `list`[ `int` ]
            List of M1M3 actuator ids.
        """
        return list(self._m1m3_actuator_id_index_table.keys())

    def get_m1m3_actuator_secondary_ids(self) -> list[int]:
        """Get a list of the M1M3 actuator secondary ids.

        Returns
        -------
        `list`[ `int` ]
            List of M1M3 actuator secondary ids.
        """
        return list(self._m1m3_actuator_id_sindex_table.keys())

    async def is_m1m3_in_engineering_mode(self) -> bool:
        """Check if M1M3 is in engineering mode.

        Returns
        -------
        `bool`
            `True` if M1M3 in engineering mode, `False` otherwise.
        """
        m1m3_detailed_state = (
            await self.rem.mtm1m3.evt_detailedState.aget(timeout=self.fast_timeout)
        ).detailedState

        return m1m3_detailed_state in self.m1m3_engineering_states

    async def run_m2_actuator_bump_test(
        self,
        actuator: int,
        force: float,
        period: float = 60,
    ) -> None:
        """M2 actuator bump test.

        Parameters
        ----------
        actuator : `int`
            Id of the actuator.
        force : `float`
            the +/- push/pull foce to be applied in N
        period : `float`, optional
            There will be two bumps and each bump will wait for (2 * period)
            seconds.
            Default time is 60 seconds.
        """
        # check that actuator_id is not hardpoint
        hardpoint_ids = await self.get_m2_hardpoints()

        # csc actuator id is 0 based and hardpoint id is 1 based
        if actuator + 1 in hardpoint_ids:
            raise RuntimeError(
                f"Cannot bump test one of the M2 hardpoints: actuator = {actuator}."
            )

        self.rem.mtm2.evt_actuatorBumpTestStatus.flush()
        await self.rem.mtm2.cmd_actuatorBumpTest.set_start(
            actuator=actuator,
            period=period,
            force=force,
        )

        await asyncio.wait_for(
            self._wait_m2_bump_test_ok(
                actuator=actuator,
            ),
            timeout=self.long_long_timeout,
        )

    async def get_m2_hardpoints(
        self,
    ) -> list[int]:
        """Retrieve the current list of M2 hardpoints.

        Returns
        -------
        `list` [ `int` ]
            List of M2 hardpoints.
        """
        m2_hard_points = await self.rem.mtm2.evt_hardpointList.aget(
            timeout=self.fast_timeout
        )
        return m2_hard_points.actuators

    async def stop_m2_bump_test(
        self,
    ) -> None:
        """Stop the M2 actuator bump test.

        Raises
        ------
        NotImplementedError
            This method is not currently implemented.
        """
        # TODO: Implement (DM-41363)
        raise NotImplementedError("TODO: Implement (DM-41363)")

    async def enable_m2_balance_system(self) -> None:
        """Enable m2 balance system."""

        m2_force_balance_system_status = (
            await self.rem.mtm2.evt_forceBalanceSystemStatus.aget(
                timeout=self.fast_timeout
            )
        )

        self.rem.mtm2.evt_forceBalanceSystemStatus.flush()

        if not m2_force_balance_system_status.status:
            self.log.debug("Enabling M2 force balance system.")
            await self.rem.mtm2.cmd_switchForceBalanceSystem.set_start(
                status=True, timeout=self.long_timeout
            )
            await self.rem.mtm2.evt_forceBalanceSystemStatus.next(
                flush=False, timeout=self.long_timeout
            )
        else:
            self.log.info("M2 force balance system already enabled. Nothing to do.")

    async def disable_m2_balance_system(self) -> None:
        """Disable m2 balance system."""

        m2_force_balance_system_status = (
            await self.rem.mtm2.evt_forceBalanceSystemStatus.aget(
                timeout=self.fast_timeout
            )
        )

        self.rem.mtm2.evt_forceBalanceSystemStatus.flush()

        if m2_force_balance_system_status.status:
            self.log.debug("Disabling M2 force balance system.")
            await self.rem.mtm2.cmd_switchForceBalanceSystem.set_start(
                status=False, timeout=self.long_timeout
            )
            await self.rem.mtm2.evt_forceBalanceSystemStatus.next(
                flush=False, timeout=self.long_timeout
            )
        else:
            self.log.info("M2 force balance system already disabled. Nothing to do.")

    async def reset_m2_forces(self) -> None:
        """Reset M2 forces."""
        await self.rem.mtm2.cmd_resetForceOffsets.start(timeout=self.long_timeout)

    async def enable_compensation_mode(self, component: str) -> None:
        """Enable compensation mode for one of the hexapods.

        Parameters
        ----------
        component : `str`
            Name of the component. Must be in `compensation_mode_components`.

        See Also
        --------
        disable_compensation_mode: Disable compensation mode.
        compensation_mode_components: Set of components with compensation mode.
        """

        await self._handle_set_compensation_mode(component, enable=True)

    async def disable_compensation_mode(self, component: str) -> None:
        """Disable compensation mode for one of the hexapods.

        Parameters
        ----------
        component : `str`
            Name of the component

        See Also
        --------
        enable_compensation_mode: Enable compensation mode.
        compensation_mode_components: Set of components with compensation mode.
        """

        await self._handle_set_compensation_mode(component, enable=False)

    async def _handle_set_compensation_mode(self, component: str, enable: bool) -> None:
        """Handle setting compensation mode.

        Parameters
        ----------
        component : `str`
            Name of the component
        enable : `bool`
            Whether to enable or disable compensation mode.

        Raises
        ------
        AssertionError
            If `component` does not support compensation mode or if it is not a
            valid MTCS component.
        """

        self.assert_has_compensation_mode(component)

        compensation_mode = await getattr(
            self.rem, component
        ).evt_compensationMode.aget(timeout=self.fast_timeout)

        if (not compensation_mode.enabled and enable) or (
            compensation_mode.enabled and not enable
        ):
            self.log.debug(
                f"Setting {component} compensation mode from {compensation_mode.enabled} to {enable}."
            )
            await getattr(self.rem, component).cmd_setCompensationMode.set_start(
                enable=1 if enable else 0, timeout=self.long_timeout
            )
        else:
            self.log.warning(
                f"Compensation mode for {component} already {enable}. Nothing to do."
            )

    def assert_has_compensation_mode(self, component: str) -> None:
        """Assert that component is part of the set of components that supports
        compensation mode.

        Parameters
        ----------
        component : `str`
            Name of the component

        Raises
        ------
        AssertionError
            If `component` does not support compensation mode or if it is not a
            valid MTCS component.
        """
        assert component in self.compensation_mode_components, (
            f"Component {component} not one of the components with compensation mode. "
            f"Choose one of {self.compensation_mode_components}."
        )

    async def move_camera_hexapod(
        self,
        x: float,
        y: float,
        z: float,
        u: float,
        v: float,
        w: float = 0.0,
        sync: bool = True,
    ) -> None:
        """Move camera hexapod.

        When the camera hexapod compensation mode is on, move it to a new
        position relative to the LUT. When the camera hexapod compensation mode
        is off, move it to a new absolute position.

        Parameters
        ----------
        x : `float`
            Hexapod-x position (microns).
        y : `float`
            Hexapod-y position (microns).
        z : `float`
            Hexapod-z position (microns).
        u : `float`
            Hexapod-u angle (degrees).
        v : `float`
            Hexapod-v angle (degrees).
        w : `float`, optional
            Hexapod-w angle (degrees). Default 0.
        sync : `bool`, optional
            Should the hexapod movement be synchronized? Default True.
        """

        compensation_mode = await self.get_compensation_mode_camera_hexapod()

        if compensation_mode.enabled:
            self.log.info(
                "Camera Hexapod compensation mode enabled. Move with respect to LUT."
            )

        await self.rem.mthexapod_1.cmd_moveInSteps.set_start(
            x=x,
            y=y,
            z=z,
            u=u,
            v=v,
            w=w,
            overwriteStepSizeFromConfig=True,
            sync=sync,
            timeout=self.hexapod_movement_timeout,
        )

        await self._handle_in_position(
            in_position_event=self.rem.mthexapod_1.evt_inPosition,
            timeout=self.hexapod_movement_timeout,
            component_name="Camera Hexapod",
        )

    async def move_rotator(
        self, position: float, wait_for_in_position: bool = True
    ) -> None:
        """Move rotator to specified position and wait for movement to
        complete.

        Parameters
        ----------
        position : `float`
            Desired rotator position (deg).
        wait_for_in_position : `bool`, optional
            Wait for rotator to reach desired position before returning the
            function? Default True.

        Raises
        ------
        RuntimeError
            If CCW following is disabled and check MTMount is enabled.
        """

        rotator_position_tolerance = self.rotator_position_tolerance
        try:
            rotator_position_tolerance = (
                await self.rem.mtrotator.evt_configuration.aget(
                    timeout=self.fast_timeout
                )
            ).positionErrorThreshold
        except asyncio.TimeoutError:
            self.log.warning(
                "Could not get rotator position error threshold. "
                "Using default value of {self.rotator_position_tolerance}."
            )

        rotator_position = await self.rem.mtrotator.tel_rotation.aget(
            timeout=self.fast_timeout
        )

        if abs(rotator_position.actualPosition - position) < rotator_position_tolerance:
            self.log.warning(
                f"Current rotator position ({rotator_position.actualPosition:.2f}) "
                f"already within tolerance ({rotator_position_tolerance}) "
                f"of desired position ({position}). "
                "Nothing to do."
            )
            return

        ccw_following = await self.rem.mtmount.evt_cameraCableWrapFollowing.aget(
            timeout=self.fast_timeout
        )
        if not ccw_following.enabled:
            if self.check.mtmount:
                raise RuntimeError(
                    "Trying to move rotator while camera cable wrap following is disabled."
                )
            else:
                self.log.warning(
                    "MTMount check is disabled."
                    " Moving rotator while camera cable wrap following is disabled."
                )

        ntries = 2
        for i in range(ntries):
            try:
                await self.rem.mtrotator.evt_heartbeat.next(
                    flush=True, timeout=self.fast_timeout
                )
            except asyncio.TimeoutError:
                self.log.warning(
                    "Could not get a heartbeat from the rotator. Move command will probably fail!"
                )

            await self.rem.mtrotator.cmd_move.set_start(
                position=position, timeout=self.long_timeout
            )

            try:
                await self._wait_mtrotator_moving_point_to_point()
            except asyncio.TimeoutError:
                self.log.warning(
                    "Expected rotator to start moving; but it remained stationary. "
                    f"Attempt {i+1} of {ntries}."
                )
            else:
                break
        else:
            raise RuntimeError(
                "Rotator did not report as moving after {ntries} attempts."
            )

        if wait_for_in_position:
            await self._handle_in_position(
                in_position_event=self.rem.mtrotator.evt_inPosition,
                timeout=self.long_long_timeout,
                component_name="MTRotator",
            )
        else:
            self.log.warning("Not waiting for rotator to reach desired position.")

    async def _wait_mtrotator_moving_point_to_point(self) -> None:
        """Wait until the rotator reports as moving point to point."""

        self.rem.mtrotator.evt_controllerState.flush()

        mtrotator_state = MTRotator.EnabledSubstate(
            (
                await self.rem.mtrotator.evt_controllerState.aget(
                    timeout=self.fast_timeout
                )
            ).enabledSubstate
        )

        while mtrotator_state != MTRotator.EnabledSubstate.MOVING_POINT_TO_POINT:
            self.log.debug(
                f"MTRotator substate: {mtrotator_state.name}; "
                " waiting until reported as MOVING_POINT_TO_POINT."
            )
            mtrotator_state = MTRotator.EnabledSubstate(
                (
                    await self.rem.mtrotator.evt_controllerState.next(
                        flush=False, timeout=self.fast_timeout
                    )
                ).enabledSubstate
            )
        self.log.debug("Rotator moving.")

    async def stop_rotator(self) -> None:
        """Stop rotator movement and wait for controller to publish Stationary
        substate event."""

        await self.rem.mtrotator.cmd_stop.start(timeout=self.long_timeout)
        await self._wait_mtrotator_stationary()

    async def move_m2_hexapod(
        self,
        x: float,
        y: float,
        z: float,
        u: float,
        v: float,
        w: float = 0.0,
        sync: bool = True,
    ) -> None:
        """Move m2 hexapod.

        When the m2 hexapod compensation mode is on, move it to a new position
        relative to the LUT. When the m2 hexapod compensation mode is off, move
        it to a new absolute position.

        Parameters
        ----------
        x : `float`
            Hexapod-x position (microns).
        y : `float`
            Hexapod-y position (microns).
        z : `float`
            Hexapod-z position (microns).
        u : `float`
            Hexapod-u angle (degrees).
        v : `float`
            Hexapod-v angle (degrees).
        w : `float`, optional
            Hexapod-w angle (degrees). Default 0.
        sync : `bool`, optional
            Should the hexapod movement be synchronized? Default True.
        """

        compensation_mode = await self.get_compensation_mode_m2_hexapod()

        if compensation_mode.enabled:
            self.log.info(
                "M2 Hexapod compensation mode enabled. Move with respect to LUT."
            )

        await self.rem.mthexapod_2.cmd_moveInSteps.set_start(
            x=x,
            y=y,
            z=z,
            u=u,
            v=v,
            w=w,
            overwriteStepSizeFromConfig=True,
            sync=sync,
            timeout=self.hexapod_movement_timeout,
        )

        await self._handle_in_position(
            in_position_event=self.rem.mthexapod_2.evt_inPosition,
            timeout=self.hexapod_movement_timeout,
            component_name="M2 Hexapod",
        )

    async def move_p2p_azel(self, az: float, el: float, timeout: float = 120.0) -> None:
        """Move telescope using point to point mode.

        Parameters
        ----------
        az : `float`
            Azimuth (in deg).
        el : `float`
            Elevation (in deg).
        timeout : `float`, optional
            Timeout for positioning the telescope, by default=120.0
            (in seconds).
        """

        async with self.m1m3_booster_valve():
            tasks = [
                asyncio.create_task(self.check_component_state(component))
                for component in self.components_to_check()
            ]
            tasks.append(
                asyncio.create_task(
                    self.rem.mtmount.cmd_moveToTarget.set_start(
                        azimuth=az,
                        elevation=el,
                        timeout=timeout,
                    )
                )
            )
            await self.process_as_completed(tasks)

    async def move_p2p_radec(
        self, ra: float, dec: float, timeout: float = 120.0
    ) -> None:
        """Move telescope using point to point mode.

        Telescope will *not* track after getting in position.

        Parameters
        ----------
        ra : `float`
            Desired right ascension (in hours).
        dec : `float`
            Desired declination (in deg).
        timeout : `float`, optional
            Timeout for positioning the telescope, by default 120.0
            (in seconds)
        """
        async with self.m1m3_booster_valve():
            azel = self.azel_from_radec(ra=ra, dec=dec)
            tasks = [
                asyncio.create_task(self.check_component_state(component))
                for component in self.components_to_check()
            ]
            tasks.append(
                asyncio.create_task(
                    self.rem.mtmount.cmd_moveToTarget.set_start(
                        azimuth=azel.az.value,
                        elevation=azel.alt.value,
                        timeout=timeout,
                    )
                )
            )
            await self.process_as_completed(tasks)

    async def offset_camera_hexapod(
        self,
        x: float,
        y: float,
        z: float,
        u: float,
        v: float,
        w: float = 0.0,
        sync: bool = True,
    ) -> None:
        """Offset camera hexapod.

        Offsets are always relative to the current hexapod position, regardless
        of the compensation mode being on or off.

        Parameters
        ----------
        x : `float`
            Hexapod-x position (microns).
        y : `float`
            Hexapod-y position (microns).
        z : `float`
            Hexapod-z position (microns).
        u : `float`
            Hexapod-u angle (degrees).
        v : `float`
            Hexapod-v angle (degrees).
        w : `float`, optional
            Hexapod-w angle (degrees). Default 0.
        sync : `bool`, optional
            Should the hexapod movement be synchronized? Default True.
        """

        offset_dof_data = self.rem.mtaos.cmd_offsetDOF.DataType()
        offset_dof_data.value[5] = z
        offset_dof_data.value[6] = x
        offset_dof_data.value[7] = y
        offset_dof_data.value[8] = u
        offset_dof_data.value[9] = v

        await self.rem.mtaos.cmd_offsetDOF.start(
            data=offset_dof_data, timeout=self.long_timeout
        )

        await self._handle_in_position(
            in_position_event=self.rem.mthexapod_1.evt_inPosition,
            timeout=self.long_timeout,
            component_name="Camera Hexapod",
        )

    async def offset_m2_hexapod(
        self,
        x: float,
        y: float,
        z: float,
        u: float,
        v: float,
        w: float = 0.0,
        sync: bool = True,
    ) -> None:
        """Offset M2 hexapod.

        Offsets are always relative to the current hexapod position, regardless
        of the compensation mode being on or off.

        Parameters
        ----------
        x : `float`
            Hexapod-x position (microns).
        y : `float`
            Hexapod-y position (microns).
        z : `float`
            Hexapod-z position (microns).
        u : `float`
            Hexapod-u angle (degrees).
        v : `float`
            Hexapod-v angle (degrees).
        w : `float`, optional
            Hexapod-w angle (degrees). Default 0.
        sync : `bool`, optional
            Should the hexapod movement be synchronized? Default True.
        """

        offset_dof_data = self.rem.mtaos.cmd_offsetDOF.DataType()
        offset_dof_data.value[0] = z
        offset_dof_data.value[1] = x
        offset_dof_data.value[2] = y
        offset_dof_data.value[3] = u
        offset_dof_data.value[4] = v

        await self.rem.mtaos.cmd_offsetDOF.start(
            data=offset_dof_data, timeout=self.long_timeout
        )

        await self._handle_in_position(
            in_position_event=self.rem.mthexapod_2.evt_inPosition,
            timeout=self.long_timeout,
            component_name="M2 Hexapod",
        )

    async def reset_camera_hexapod_position(self) -> None:
        """Reset position of the camera hexapod."""

        await self.move_camera_hexapod(x=0.0, y=0.0, z=0.0, u=0.0, v=0.0)

    async def reset_m2_hexapod_position(self) -> None:
        """Reset position of the M2 hexapod."""
        await self.move_m2_hexapod(x=0.0, y=0.0, z=0.0, u=0.0, v=0.0)

    async def get_compensation_mode_camera_hexapod(
        self,
    ) -> salobj.type_hints.BaseMsgType:
        """Return the last sample of `compensationMode` event from camera
        hexapod.

        Returns
        -------
        `MTHexapod_logevent_compensationMode`
        """
        return await self.rem.mthexapod_1.evt_compensationMode.aget(
            timeout=self.fast_timeout
        )

    async def get_compensation_mode_m2_hexapod(self) -> salobj.type_hints.BaseMsgType:
        """Return the last sample of `compensationMode` event from m2 hexapod.

        Returns
        -------
        `MTHexapod_logevent_compensationMode`
        """
        return await self.rem.mthexapod_2.evt_compensationMode.aget(
            timeout=self.fast_timeout
        )

    async def get_m1m3_applied_balance_forces(self) -> salobj.type_hints.BaseMsgType:
        """Returns the last sample of `appliedBalanceForces` data from m1m3.

        Returns
        -------
        `MTM1M3_logevent_appliedBalanceForces` or `MTM1M3_appliedBalanceForces`
        """
        return await (
            self.rem.mtm1m3.evt_appliedBalanceForces.aget(timeout=self.fast_timeout)
            if hasattr(self.rem.mtm1m3, "evt_appliedBalanceForces")
            else self.rem.mtm1m3.tel_appliedBalanceForces.aget(
                timeout=self.fast_timeout
            )
        )

    def map_slew_setting_to_attribute(
        self, setting_enum: MTM1M3.SetSlewControllerSettings
    ) -> str:
        """
        Maps a SetSlewControllerSettings enum to the corresponding attribute
        returned by the evt_slew_controller_settings.

        Parameters
        ----------
        setting_enum : MTM1M3.SetSlewControllerSettings
            The enum member to be mapped.

        Returns
        -------
        str
            The corresponding attribute name.
        """
        setting_to_attribute = {
            "ACCELERATIONFORCES": "useAccelerationForces",
            "BALANCEFORCES": "useBalanceForces",
            "BOOSTERVALVES": "triggerBoosterValves",
            "VELOCITYFORCES": "useVelocityForces",
        }
        return setting_to_attribute[setting_enum.name]

    async def get_m1m3_slew_controller_settings(self) -> dict:
        """
        Retrieve the current M1M3 slew controller settings.

        Returns
        -------
        dict
            A dictionary containing the current settings, where the keys are
            the names used in the SetSlewControllerSettings enumeration.

        Raises
        ------
        RuntimeError
            If the expected attribute is not found in the event.
        """
        settings_event = await self.rem.mtm1m3.evt_slewControllerSettings.aget(
            timeout=self.fast_timeout
        )

        expected_attributes = {
            "ACCELERATIONFORCES": "useAccelerationForces",
            "BALANCEFORCES": "useBalanceForces",
            "BOOSTERVALVES": "triggerBoosterValves",
            "VELOCITYFORCES": "useVelocityForces",
        }

        settings = {}
        for key, attr in expected_attributes.items():
            # Convert string key to enum member
            enum_member = MTM1M3.SetSlewControllerSettings[key]
            mapped_attr = self.map_slew_setting_to_attribute(enum_member)
            if not hasattr(settings_event, mapped_attr):
                raise RuntimeError(f"Expected attribute '{mapped_attr}' not found.")
            settings[key] = getattr(settings_event, mapped_attr)

        return settings

    async def next_m1m3_applied_balance_forces(
        self, flush: bool
    ) -> salobj.type_hints.BaseMsgType:
        """Returns the next sample of `appliedBalanceForces` data from m1m3.

        Parameters
        ----------
        flush : `bool`
            Flush the topic queue before getting the next sample?

        Returns
        -------
        `MTM1M3_logevent_appliedBalanceForces` or `MTM1M3_appliedBalanceForces`
        """
        return await (
            self.rem.mtm1m3.evt_appliedBalanceForces.next(
                flush=flush, timeout=self.fast_timeout
            )
            if hasattr(self.rem.mtm1m3, "evt_appliedBalanceForces")
            else self.rem.mtm1m3.tel_appliedBalanceForces.aget(
                flush=flush, timeout=self.fast_timeout
            )
        )

    async def _ready_to_take_data(self) -> None:
        """Placeholder, still needs to be implemented."""
        # TODO: Finish implementation.

        try:
            self.scheduled_coro.append(
                asyncio.create_task(
                    self.wait_for_inposition(
                        timeout=self.long_timeout,
                    )
                )
            )
            self.scheduled_coro.append(asyncio.create_task(self.monitor_position()))

            await self.process_as_completed(self.scheduled_coro)
        except asyncio.TimeoutError:
            self.log.warning("Mount, Camera Hexapod or Rotator not in position.")

    async def open_m1m3_booster_valve(self) -> None:
        """Open M1M3 booster valves."""
        if self.check.mtm1m3:
            # await self.enter_m1m3_engineering_mode()
            # await self.disable_m1m3_balance_system()
            await self.enable_m1m3_balance_system()
            await self._handle_m1m3_booster_valve(open=True)
        else:
            self.log.info("M1M3 check disabled.")

    async def close_m1m3_booster_valve(self) -> None:
        """Close M1M3 booster valves."""
        if self.check.mtm1m3:
            await self._handle_m1m3_booster_valve(open=False)

    async def _handle_m1m3_booster_valve(self, open: bool) -> None:
        """Handle opening the M1M3 booster valves"""

        desired_state = "open" if open else "close"
        # xml 16/17/19 compatibility
        if hasattr(self.rem.mtm1m3, "cmd_setAirSlewFlag"):
            force_actuator_state = await self.rem.mtm1m3.evt_forceControllerState.aget(
                timeout=self.fast_timeout
            )
            if force_actuator_state.slewFlag != open:
                self.log.info(f"Setting booster valves to {desired_state}.")
                self.rem.mtm1m3.evt_forceControllerState.flush()
                await self.rem.mtm1m3.cmd_setAirSlewFlag.set_start(
                    slewFlag=open, timeout=self.fast_timeout
                )
                while force_actuator_state.slewFlag != open:
                    self.log.debug(f"Waiting for valve to {desired_state}.")
                    force_actuator_state = (
                        await self.rem.mtm1m3.evt_forceControllerState.next(
                            flush=False, timeout=self.long_timeout
                        )
                    )
                self.log.debug(f"Booster valve {desired_state}.")
            else:
                self.log.info(f"Booster valve already {desired_state}.")
        elif hasattr(self.rem.mtm1m3, "cmd_setSlewFlag"):
            force_actuator_state = await self.rem.mtm1m3.evt_forceControllerState.aget(
                timeout=self.fast_timeout
            )
            if force_actuator_state.slewFlag != open:
                self.log.info(f"Setting booster valves to {desired_state}.")
                self.rem.mtm1m3.evt_forceControllerState.flush()
                cmd = (
                    self.rem.mtm1m3.cmd_setSlewFlag
                    if open
                    else self.rem.mtm1m3.cmd_clearSlewFlag
                )
                cmd_task = asyncio.create_task(cmd.start(timeout=self.long_timeout))

                while force_actuator_state.slewFlag != open:
                    self.log.info(
                        f"Waiting for valve to {desired_state}. "
                        f"Slew flag active: {force_actuator_state.slewFlag}."
                    )
                    try:
                        force_actuator_state = (
                            await self.rem.mtm1m3.evt_forceControllerState.next(
                                flush=False, timeout=self.fast_timeout
                            )
                        )
                    except asyncio.TimeoutError:
                        if cmd_task.done():
                            await cmd_task
                        else:
                            self.log.info(
                                "Timeout waiting for force controller state; "
                                "command still executing. "
                                "Continuing..."
                            )
                if cmd_task.done():
                    await cmd_task
                else:
                    cmd_task.cancel()
                    try:
                        cmd_task
                    except asyncio.CancelledError:
                        pass
                self.log.info(f"Booster valve {desired_state}.")
            else:
                self.log.info(f"Booster valve already {desired_state}.")
        else:
            booster_valve_status = await self.rem.mtm1m3.evt_boosterValveStatus.aget(
                timeout=self.fast_timeout
            )

            if booster_valve_status.slewFlag != open:
                self.log.info(f"Setting booster valves to {desired_state}.")
                self.rem.mtm1m3.evt_boosterValveStatus.flush()
                if open:
                    await self.rem.mtm1m3.cmd_boosterValveOpen.start(
                        timeout=self.fast_timeout
                    )
                else:
                    await self.rem.mtm1m3.cmd_boosterValveClose.start(
                        timeout=self.fast_timeout
                    )
                while booster_valve_status.slewFlag != open:
                    self.log.debug(f"Waiting for valve to {desired_state}.")
                    booster_valve_status = (
                        await self.rem.mtm1m3.evt_boosterValveStatus.next(
                            flush=False, timeout=self.long_timeout
                        )
                    )
                self.log.debug(f"Booster valve {desired_state}.")
            else:
                self.log.info(f"Booster valve already {desired_state}.")

    @contextlib.asynccontextmanager
    async def m1m3_booster_valve(self) -> typing.AsyncIterator[None]:
        """Context manager to handle opening/closing M1M3 booster valves."""

        try:
            await self.open_m1m3_booster_valve()
            yield
        except Exception:
            raise
        else:
            await self.wait_m1m3_settle()
            await self.close_m1m3_booster_valve()

    @contextlib.asynccontextmanager
    async def ready_to_offset(self) -> typing.AsyncIterator[None]:
        """Make sure telescope is ready to perform an offset.

        Overrides the parent class to implement setting/unsetting
        the slew flag on m1m3.
        """
        async with self.m1m3_booster_valve():
            yield

    async def wait_m1m3_settle(self) -> None:
        """Wait until m1m3 has settle."""
        # For now this method will only sleep for m1m3_settle_time.
        # Later we need to implement a better way to check that the hardpoint
        # forces have settle. See OBS-194.
        self.log.debug("Waiting for m1m3 to settle.")
        await asyncio.sleep(self.m1m3_settle_time)

    async def set_m1m3_slew_controller_settings(
        self, slew_setting: enum.IntEnum, enable_slew_management: bool
    ) -> None:
        """
        Set a specific M1M3 slew controller setting based on the provided
        enumeration.

        Parameters
        ----------
        slew_setting : enum.IntEnum
            The specific force component setting to be changed.
        enable_slew_management : bool
            True to enable, False to disable the specified force component
            controlled by the slew controller.
        """
        if not isinstance(slew_setting, MTM1M3.SetSlewControllerSettings):
            raise ValueError(f"Invalid slew setting: {slew_setting}")

        setting_key = slew_setting.name

        current_settings = await self.get_m1m3_slew_controller_settings()
        if current_settings[setting_key] == enable_slew_management:
            self.log.info(
                f"M1M3 {setting_key} is already set to {enable_slew_management}."
            )
            return

        # Ensure M1M3 is in engineering mode
        if not await self.is_m1m3_in_engineering_mode():
            self.log.info("Setting M1M3 to engineering mode.")
            await self.enter_m1m3_engineering_mode()

        self.log.info(f"Setting M1M3 {setting_key} to {enable_slew_management}.")
        await self.rem.mtm1m3.cmd_setSlewControllerSettings.set_start(
            slewSettings=slew_setting,
            enableSlewManagement=enable_slew_management,
            timeout=self.fast_timeout,
        )

        self.log.info(f"M1M3 {setting_key} setting updated successfully.")

    async def disable_aos_closed_loop(self) -> None:
        self.rem.mtaos.evt_closedLoopState.flush()
        await self.rem.mtaos.cmd_stopClosedLoop.start(
            timeout=self.aos_closed_loop_timeout
        )

        closed_loop_state = await self.rem.mtaos.evt_closedLoopState.aget(
            timeout=self.long_long_timeout
        )

        while closed_loop_state.state != MTAOS.ClosedLoopState.IDLE:
            self.log.debug(
                f"Closed loop state: {MTAOS.ClosedLoopState(closed_loop_state.state).name}."
            )

            closed_loop_state = await self.rem.mtaos.evt_closedLoopState.next(
                flush=False, timeout=self.long_long_timeout
            )
        self.log.info(
            f"Closed loop state: {MTAOS.ClosedLoopState(closed_loop_state.state).name}."
        )

    async def enable_aos_closed_loop(self, config: dict) -> None:
        self.rem.mtaos.evt_closedLoopState.flush()

        await self.rem.mtaos.cmd_startClosedLoop.set_start(
            config=config, timeout=self.aos_closed_loop_timeout
        )

        self.log.info("Waiting for closed loop to be ready.")
        closed_loop_state = await self.rem.mtaos.evt_closedLoopState.aget(
            timeout=self.long_long_timeout
        )

        while closed_loop_state.state != MTAOS.ClosedLoopState.WAITING_IMAGE:
            if closed_loop_state.state == MTAOS.ClosedLoopState.ERROR:
                raise RuntimeError("Closed loop in Error state.")
            else:
                self.log.info(
                    f"closed loop state: {MTAOS.ClosedLoopState(closed_loop_state.state).name}."
                )

            closed_loop_state = await self.rem.mtaos.evt_closedLoopState.next(
                flush=False, timeout=self.long_long_timeout
            )
        self.log.info(
            f"Closed loop state: {MTAOS.ClosedLoopState(closed_loop_state.state).name}."
        )

    @property
    def m1m3_engineering_states(self) -> set[MTM1M3.DetailedStates]:
        """M1M3 engineering states.

        Returns
        -------
        `set`[ `MTM1M3.DetailedStates` ]
            Set with the M1M3 detailed states.
        """
        return {
            detailed_state
            for detailed_state in MTM1M3.DetailedStates
            if "ENGINEERING" in detailed_state.name
        }

    @property
    def compensation_mode_components(self) -> typing.Set[str]:
        """Set with the name of the components that support compensation
        mode.
        """
        return {"mthexapod_1", "mthexapod_2"}

    @property
    def plate_scale(self) -> float:
        """Plate scale in mm/arcsec."""
        return mtcs_constants.plate_scale

    @property
    def ptg_name(self) -> str:
        """Return name of the pointing component."""
        return "mtptg"

    @property
    def dome_trajectory_name(self) -> str:
        """Return name of the DomeTrajectory component."""
        return "mtdometrajectory"

    @property
    def CoordFrame(self) -> enum.IntEnum:
        """Return CoordFrame enumeration."""
        return MTPtg.CoordFrame

    @property
    def RotFrame(self) -> enum.IntEnum:
        """Return RotFrame enumeration."""
        return MTPtg.RotFrame

    @property
    def RotMode(self) -> enum.IntEnum:
        """Return RotMode enumeration."""
        return MTPtg.RotMode

    @property
    def WrapStrategy(self) -> enum.IntEnum:
        """Return WrapStrategy enumeration"""
        return MTPtg.WrapStrategy

    @property
    def valid_use_cases(self) -> MTCSUsages:
        """Returns valid usages.

        Returns
        -------
        usages: enum

        """
        return MTCSUsages()

    @property
    def usages(self) -> typing.Dict[int, UsagesResources]:
        if self._usages is None:
            usages = super().usages

            usages[self.valid_use_cases.All] = UsagesResources(
                components_attr=self.components_attr,
                readonly=False,
                generics=[
                    "start",
                    "enable",
                    "disable",
                    "standby",
                    "exitControl",
                    "enterControl",
                    "summaryState",
                    "configurationsAvailable",
                    "heartbeat",
                ],
                mtptg=[
                    "azElTarget",
                    "focusNameSelected",
                    "offsetAzEl",
                    "offsetRADec",
                    "planetTarget",
                    "pointAddData",
                    "pointNewFile",
                    "raDecTarget",
                    "stopTracking",
                    "target",
                    "timeAndDate",
                ],
                mtrotator=[
                    "configuration",
                    "rotation",
                    "inPosition",
                    "controllerState",
                    "target",
                ],
                mtmount=[
                    "azimuth",
                    "elevation",
                    "elevationInPosition",
                    "elevationMotionState",
                    "azimuthInPosition",
                    "azimuthMotionState",
                    "cameraCableWrapFollowing",
                    "mirrorCoversMotionState",
                    "mirrorCoversSystemState",
                    "mirrorCoverLocksMotionState",
                    "azimuthHomed",
                    "elevationHomed",
                ],
                mtm1m3=[
                    "boosterValveStatus",
                    "forceActuatorState",
                    "detailedState",
                    "forceControllerState",
                    "slewControllerSettings",
                ],
                mtdome=[
                    "azimuth",
                    "lightWindScreen",
                    "azMotion",
                    "azEnabled",
                    "shutterMotion",
                    "louversMotion",
                ],
                mtdometrajectory=[
                    "followingMode",
                    "telescopeVignetted",
                ],
                mthexapod_1=["compensationMode"],
                mthexapod_2=["compensationMode"],
                mtm2=["forceBalanceSystemStatus"],
                mtaos=["closedLoopState"],
            )

            usages[self.valid_use_cases.Slew] = UsagesResources(
                components_attr=self.components_attr,
                readonly=False,
                generics=["summaryState", "configurationsAvailable", "heartbeat"],
                mtaos=["closedLoopState"],
                mtptg=[
                    "azElTarget",
                    "raDecTarget",
                    "planetTarget",
                    "stopTracking",
                    "offsetAzEl",
                    "offsetRADec",
                    "pointAddData",
                    "pointNewFile",
                    "pointAddData",
                    "timeAndDate",
                    "target",
                    "currentTarget",
                    "focusNameSelected",
                ],
                mtrotator=[
                    "configuration",
                    "rotation",
                    "inPosition",
                    "controllerState",
                    "target",
                ],
                mtmount=[
                    "azimuth",
                    "elevation",
                    "elevationInPosition",
                    "elevationMotionState",
                    "azimuthInPosition",
                    "azimuthMotionState",
                    "cameraCableWrapFollowing",
                    "mirrorCoversMotionState",
                ],
                mtdome=[
                    "azimuth",
                    "lightWindScreen",
                    "azMotion",
                    "shutterMotion",
                    "azEnabled",
                ],
                mtdometrajectory=[
                    "followingMode",
                    "telescopeVignetted",
                ],
                mtm1m3=[
                    "boosterValveStatus",
                    "forceActuatorState",
                    "detailedState",
                    "forceControllerState",
                ],
                mthexapod_1=[
                    "compensationMode",
                ],
                mthexapod_2=[
                    "compensationMode",
                ],
            )

            usages[self.valid_use_cases.StartUp] = UsagesResources(
                components_attr=self.components_attr,
                readonly=False,
                generics=[
                    "start",
                    "enable",
                    "disable",
                    "standby",
                    "exitControl",
                    "enterControl",
                    "summaryState",
                    "configurationsAvailable",
                    "heartbeat",
                ],
                mtptg=["azElTarget", "stopTracking", "focusNameSelected"],
                mtmount=[
                    "azimuth",
                    "elevation",
                    "elevationInPosition",
                    "azimuthInPosition",
                    "cameraCableWrapFollowing",
                ],
            )

            usages[self.valid_use_cases.Shutdown] = UsagesResources(
                components_attr=self.components_attr,
                readonly=False,
                generics=[
                    "start",
                    "enable",
                    "disable",
                    "standby",
                    "exitControl",
                    "enterControl",
                    "summaryState",
                    "configurationsAvailable",
                    "heartbeat",
                ],
                mtptg=["azElTarget", "stopTracking", "focusNameSelected"],
                mtmount=[
                    "azimuth",
                    "elevation",
                    "elevationInPosition",
                    "azimuthInPosition",
                    "cameraCableWrapFollowing",
                ],
            )

            usages[self.valid_use_cases.PrepareForFlatfield] = UsagesResources(
                components_attr=self.components_attr,
                readonly=False,
                generics=[
                    "start",
                    "enable",
                    "disable",
                    "standby",
                    "exitControl",
                    "enterControl",
                    "summaryState",
                    "configurationsAvailable",
                    "heartbeat",
                ],
            )

            usages[self.valid_use_cases.AOS] = UsagesResources(
                components_attr=[
                    "mtaos",
                    "mthexapod_1",
                    "mthexapod_2",
                ],
                readonly=False,
                mtaos=[
                    "degreeOfFreedom",
                    "wavefrontError",
                    "startClosedLoop",
                    "stopClosedLoop",
                    "closedLoopState",
                ],
                mthexapod_1=[
                    "application",
                ],
                mthexapod_2=[
                    "application",
                ],
            )

            usages[self.valid_use_cases.PrepareForVent] = UsagesResources(
                components_attr=[
                    "mtptg",
                    "mtmount",
                    "mtaos",
                    "mtm1m3",
                    "mtrotator",
                    "mtdome",
                    "mtdometrajectory",
                ],
                readonly=False,
                generics=["summaryState"],
                mtrotator=[
                    "configuration",
                    "rotation",
                    "inPosition",
                    "controllerState",
                    "target",
                ],
                mtmount=[
                    "azimuth",
                    "elevation",
                    "elevationInPosition",
                    "elevationMotionState",
                    "azimuthInPosition",
                    "azimuthMotionState",
                    "cameraCableWrapFollowing",
                    "mirrorCoversMotionState",
                    "mirrorCoverLocksMotionState",
                    "target",
                ],
                mtm1m3=[
                    "forceControllerState",
                    "boosterValveStatus",
                ],
                mtdome=[
                    "azimuth",
                    "azMotion",
                    "shutterMotion",
                    "louversMotion",
                ],
                mtdometrajectory=[
                    "followingMode",
                ],
                mtaos=["closedLoopState"],
            )

            usages[self.valid_use_cases.DryTest] = UsagesResources(
                components_attr=(), readonly=True
            )

            self._usages = usages

        return self._usages
