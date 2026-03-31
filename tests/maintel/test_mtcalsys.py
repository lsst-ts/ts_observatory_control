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

import asyncio
import logging
import types
import unittest.mock

import numpy as np
from lsst.ts import salobj
from lsst.ts.observatory.control.maintel.comcam import ComCam, ComCamUsages
from lsst.ts.observatory.control.maintel.mtcalsys import MTCalsys, MTCalsysUsages
from lsst.ts.observatory.control.mock import RemoteGroupAsyncMock
from lsst.ts.utils import index_generator
from lsst.ts.xml.enums.TunableLaser import LaserDetailedState


class TestMTCalsys(RemoteGroupAsyncMock):

    @property
    def remote_group(self) -> MTCalsys:
        """The remote_group property."""
        return self.mtcalsys

    async def setup_mocks(self) -> None:
        self.mtcalsys.rem.electrometer_103.configure_mock(
            **{
                "evt_largeFileObjectAvailable.next.side_effect": self.mock_electrometer_lfoa
            }
        )
        self.mtcalsys.rem.fiberspectrograph_101.configure_mock(
            **{
                "evt_largeFileObjectAvailable.next.side_effect": self.mock_fiberspectrograph_lfoa
            }
        )
        self.mtcalsys.rem.tunablelaser.configure_mock()

        self.mtcalsys.rem.cbp.configure_mock()

        self.mtcalsys.rem.cbp.configure_mock(
            **{"tel_parked.next.side_effect": self.mock_cbp_parked_telemetry}
        )

    async def setup_types(self) -> None:
        pass

    @classmethod
    def setUpClass(cls) -> None:
        """This classmethod is only called once, when preparing the unit
        test.
        """

        cls.log = logging.getLogger(cls.__name__)

        # Pass in a string as domain to prevent MTCalsys from trying to create
        # a domain by itself. When using DryTest usage, the class won't create
        # any remote. When this method is called there is no event loop
        # running so all asyncio facilities will fail to create. This is later
        # rectified in the asyncSetUp.
        cls.mtcalsys = MTCalsys(
            domain="FakeDomain", log=cls.log, intended_usage=MTCalsysUsages.DryTest
        )

        [
            setattr(cls.mtcalsys.check, component, True)  # type: ignore
            for component in cls.mtcalsys.components_attr
        ]

        cls.image_index = index_generator()
        cls.electrometer_projector_index = index_generator()
        cls.fiberspectrograph_blue_index = index_generator()
        cls.fiberspectrograph_red_index = index_generator()
        cls.linearstage_led_select_index = index_generator()
        cls.linearstage_led_focus_index = index_generator()
        cls.linearstage_laser_focus_index = index_generator()
        cls.linearstage_select_index = index_generator()

    def test_load_calibration_config_file(self) -> None:
        self.mtcalsys.load_calibration_config_file()

        assert "whitelight_r_57_daily" in self.mtcalsys.get_configuration_options()

    async def test_setup_electrometers(self) -> None:

        config_data = self.mtcalsys.get_calibration_configuration(
            "whitelight_r_57_daily"
        )

        await self.mtcalsys.setup_electrometers(
            mode=str(config_data["electrometer_mode"]),
            range=float(config_data["electrometer_range"]),
            integration_time=float(config_data["electrometer_integration_time"]),
        )

        self.mtcalsys.electrometer_flatfield.cmd_performZeroCalib.start.assert_awaited_with(
            timeout=self.mtcalsys.long_timeout
        )
        self.mtcalsys.electrometer_flatfield.cmd_setDigitalFilter.set_start.assert_awaited_with(
            activateFilter=False,
            activateAvgFilter=False,
            activateMedFilter=False,
            timeout=self.mtcalsys.long_timeout,
        )

    async def test_change_laser_wavelength(self) -> None:

        await self.mtcalsys.change_laser_wavelength(wavelength=500.0)

    async def test_setup_laser(self) -> None:
        config_data = self.mtcalsys.get_calibration_configuration("laser_functional")

        await self.mtcalsys.setup_laser(
            mode=config_data["laser_mode"],
            wavelength=config_data["wavelength"],
            optical_configuration=config_data["optical_configuration"],
            use_projector=False,
        )

        self.mtcalsys.rem.tunablelaser.cmd_setOpticalConfiguration.set_start.assert_awaited_with(
            configuration=config_data["optical_configuration"],
            timeout=self.mtcalsys.long_timeout,
        )

    async def test_setup_cbp(self) -> None:
        azimuth = 0
        elevation = 0
        rotation = 9

        await self.mtcalsys.setup_cbp(
            azimuth=azimuth,
            elevation=elevation,
            rotation=rotation,
        )

    async def test_laser_start_propagation(self) -> None:
        await self.mtcalsys.laser_start_propagate()

        self.mtcalsys.rem.tunablelaser.cmd_startPropagateLaser.start.assert_awaited_with(
            timeout=self.mtcalsys.laser_warmup
        )

    async def test_laser_stop_propagation(self) -> None:
        await self.mtcalsys.laser_stop_propagate()

        self.mtcalsys.rem.tunablelaser.cmd_stopPropagateLaser.start.assert_awaited_with(
            timeout=self.mtcalsys.laser_warmup
        )

    async def test_park_projector(self) -> None:
        await self.mtcalsys.park_projector()

        self.mtcalsys.rem.ledprojector.cmd_switchAllOff.start.assert_awaited_with(
            timeout=self.mtcalsys.long_timeout
        )

    async def test_take_fiber_spectrograph_dark(self) -> None:
        self.mtcalsys.use_fiberspectrograph_red = True
        self.mtcalsys.use_fiberspectrograph_blue = True

        try:
            dark_exposures = await self.mtcalsys.take_fiber_spectrograph_dark(
                group_id="GID_TEST"
            )
        finally:
            self.mtcalsys.use_fiberspectrograph_red = False
            self.mtcalsys.use_fiberspectrograph_blue = False

        assert len(dark_exposures["red"]) == 1
        assert len(dark_exposures["blue"]) == 1

        self.mtcalsys.rem.ledprojector.cmd_switchAllOff.start.assert_awaited_with(
            timeout=self.mtcalsys.long_timeout
        )
        # Laser was not reported as propagating, so it should not have been
        # touched.
        self.mtcalsys.rem.tunablelaser.cmd_stopPropagateLaser.start.assert_not_awaited()
        self.mtcalsys.rem.tunablelaser.cmd_startPropagateLaser.start.assert_not_awaited()

    def mock_laser_propagating_initially(self) -> None:
        """Make the tunablelaser mock behave like a real laser that starts
        out Enabled and propagating: querying its detailed state reflects
        whichever of stopPropagateLaser/startPropagateLaser was called most
        recently.
        """
        self.summary_state["tunablelaser"].summaryState = salobj.State.ENABLED

        laser_state = {"detailedState": LaserDetailedState.PROPAGATING_CONTINUOUS_MODE}

        async def get_detailed_state(
            *args: object, **kwargs: object
        ) -> types.SimpleNamespace:
            return types.SimpleNamespace(detailedState=laser_state["detailedState"])

        async def stop_propagating(*args: object, **kwargs: object) -> None:
            laser_state["detailedState"] = (
                LaserDetailedState.NONPROPAGATING_CONTINUOUS_MODE
            )

        async def start_propagating(*args: object, **kwargs: object) -> None:
            laser_state["detailedState"] = (
                LaserDetailedState.PROPAGATING_CONTINUOUS_MODE
            )

        self.mtcalsys.rem.tunablelaser.evt_detailedState.aget.side_effect = (
            get_detailed_state
        )
        self.mtcalsys.rem.tunablelaser.evt_detailedState.next.side_effect = (
            get_detailed_state
        )
        self.mtcalsys.rem.tunablelaser.cmd_stopPropagateLaser.start.side_effect = (
            stop_propagating
        )
        self.mtcalsys.rem.tunablelaser.cmd_startPropagateLaser.start.side_effect = (
            start_propagating
        )

    async def test_take_fiber_spectrograph_dark_laser_propagating(self) -> None:
        self.mock_laser_propagating_initially()

        await self.mtcalsys.take_fiber_spectrograph_dark(group_id="GID_TEST")

        self.mtcalsys.rem.tunablelaser.cmd_stopPropagateLaser.start.assert_awaited_with(
            timeout=self.mtcalsys.laser_warmup
        )
        self.mtcalsys.rem.tunablelaser.cmd_startPropagateLaser.start.assert_awaited_with(
            timeout=self.mtcalsys.laser_warmup
        )

    async def test_take_fiber_spectrograph_dark_led_failure_restarts_laser(
        self,
    ) -> None:
        self.mock_laser_propagating_initially()
        self.mtcalsys.rem.ledprojector.cmd_switchAllOff.start.side_effect = (
            RuntimeError("LED projector unreachable")
        )

        with self.assertRaises(RuntimeError):
            await self.mtcalsys.take_fiber_spectrograph_dark(group_id="GID_TEST")

        # Even though taking the dark failed, the laser must still have been
        # restarted since it was propagating beforehand.
        self.mtcalsys.rem.tunablelaser.cmd_startPropagateLaser.start.assert_awaited_with(
            timeout=self.mtcalsys.laser_warmup
        )

    async def test_prepare_for_whitelight_flat(self) -> None:
        mock_lsst = ComCam(
            "FakeDomain", log=self.log, intended_usage=ComCamUsages.DryTest
        )
        mock_lsst.rem.cccamera = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera.evt_startIntegration.aget.configure_mock(
            side_effect=self.mock_aget_start_integration
        )
        mock_lsst.rem.cccamera.evt_startIntegration.next.configure_mock(
            side_effect=self.mock_start_integration
        )
        mock_lsst.rem.cccamera.evt_endReadout.next.configure_mock(
            side_effect=self.mock_end_readout
        )
        mock_lsst.rem.cccamera.evt_endSetFilter.next.configure_mock(filterName="r_57")

        self.mtcalsys.mtcamera = mock_lsst
        self.mtcalsys.linearstage_projector_select.tel_position.position = (
            unittest.mock.Mock(return_value=9.96)
        )
        try:
            await self.mtcalsys.prepare_for_flat("whitelight_r_57_daily")
        finally:
            self.mtcalsys.mtcamera = None

    async def test_get_projector_setup(self) -> None:
        output = await self.mtcalsys.get_projector_setup()

        assert output[0] == "misaligned"

    async def mock_aget_start_integration(
        self, timeout: float
    ) -> types.SimpleNamespace:

        self.current_image_index = next(self.image_index)
        self.log.debug(
            f"Calling mock aget start integration: {self.current_image_index=}."
        )
        return types.SimpleNamespace(
            imageName=f"A_B_20240523_{self.current_image_index:04d}", exposureTime=1.0
        )

    async def mock_start_integration(
        self, flush: bool, timeout: float
    ) -> types.SimpleNamespace:

        self.log.debug(f"Calling mock start integration: {self.current_image_index=}.")
        return types.SimpleNamespace(
            imageName=f"A_B_20240523_{self.current_image_index:04d}", exposureTime=1.0
        )

    async def mock_end_readout(
        self, flush: bool, timeout: float
    ) -> types.SimpleNamespace:
        self.log.debug(f"Calling mock end readout: {self.current_image_index=}.")
        await asyncio.sleep(0.1)
        return types.SimpleNamespace(
            imageName=f"A_B_20240523_{self.current_image_index:04d}"
        )

    async def mock_electrometer_lfoa(
        self, flush: bool, timeout: float
    ) -> types.SimpleNamespace:
        image_index = next(self.electrometer_projector_index)
        self.log.debug(f"Calling mock electrometer lfoa: {image_index=}.")
        await asyncio.sleep(0.25)
        return types.SimpleNamespace(
            url=f"https://electrometer_20240523_{image_index:04d}"
        )

    async def mock_fiberspectrograph_lfoa(
        self, flush: bool, timeout: float
    ) -> types.SimpleNamespace:
        image_index = next(self.fiberspectrograph_blue_index)
        self.log.debug(f"Calling mock fiberspectrograph lfoa: {image_index=}.")
        await asyncio.sleep(0.3)
        return types.SimpleNamespace(
            url=f"https://fiberspectrograph_20240523_{image_index:04d}"
        )

    async def test_run_calibration_sequence_white_light(self) -> None:

        mock_lsst = ComCam(
            "FakeDomain", log=self.log, intended_usage=ComCamUsages.DryTest
        )
        mock_lsst.take_flats = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera.evt_endSetFilter.next.configure_mock(filterName="u_24")
        mock_lsst.get_available_filters = unittest.mock.AsyncMock(
            return_value=["u_24,g_6,r_57,i_39,z_20"]
        )

        self.mtcalsys.mtcamera = mock_lsst

        try:
            calibration_summary = await self.mtcalsys.run_calibration_sequence(
                "whitelight_u_24_test", exposure_metadata=dict()
            )
        finally:
            self.mtcalsys.mtcamera = None

        config_data = self.mtcalsys.get_calibration_configuration(
            "whitelight_u_24_test"
        )

        assert "sequence_name" in calibration_summary
        assert calibration_summary["sequence_name"] == "whitelight_u_24_test"
        assert "steps" in calibration_summary
        self.log.debug(f"number of steps: {len(calibration_summary['steps'])}")
        assert (
            len(calibration_summary["steps"])
            == len(config_data["exposure_times"]) * config_data["n_flat"]
        )
        for mtcamera_exposure_info in calibration_summary["steps"][0][
            "mtcamera_exposure_info"
        ].values():
            assert len(mtcamera_exposure_info["electrometer_exposure_result"]) == 1

        entries = await self.mtcalsys.exposure_log.get_entries()
        assert len(entries) == len(calibration_summary["steps"])
        assert all(e["status"] == "success" for e in entries)

    async def test_run_calibration_sequence_ptc(self) -> None:

        mock_lsst = ComCam(
            "FakeDomain", log=self.log, intended_usage=ComCamUsages.DryTest
        )
        mock_lsst.take_flats = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera.evt_endSetFilter.next.configure_mock(filterName="u_24")
        mock_lsst.get_available_filters = unittest.mock.AsyncMock(
            return_value=["u_24,g_6,r_57,i_39,z_20"]
        )

        self.mtcalsys.mtcamera = mock_lsst

        try:
            calibration_summary = await self.mtcalsys.run_calibration_sequence(
                "ptc_daily_test", exposure_metadata=dict()
            )
        finally:
            self.mtcalsys.mtcamera = None

        config_data = self.mtcalsys.get_calibration_configuration("ptc_daily_test")

        assert "sequence_name" in calibration_summary
        assert calibration_summary["sequence_name"] == "ptc_daily_test"
        assert "steps" in calibration_summary
        self.log.debug(f"number of steps: {len(calibration_summary['steps'])}")
        assert (
            len(calibration_summary["steps"])
            == np.sum(
                config_data["constrained_random_exposure_times"]["samples_per_bin"]
            )
            * config_data["n_flat"]
        )
        for mtcamera_exposure_info in calibration_summary["steps"][0][
            "mtcamera_exposure_info"
        ].values():
            assert len(mtcamera_exposure_info["electrometer_exposure_result"]) == 1

        entries = await self.mtcalsys.exposure_log.get_entries()
        assert len(entries) == len(calibration_summary["steps"])
        assert all(e["status"] == "success" for e in entries)

    async def test_run_calibration_sequence_mono(self) -> None:

        mock_lsst = ComCam(
            "FakeDomain", log=self.log, intended_usage=ComCamUsages.DryTest
        )
        mock_lsst.take_flats = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera.evt_endSetFilter.next.configure_mock(filterName="r_57")
        mock_lsst.get_available_filters = unittest.mock.AsyncMock(
            return_value=["u_24,g_6,r_57,i_39,z_20"]
        )

        self.mtcalsys.mtcamera = mock_lsst

        sequence_name = "scan_r_unittest"

        try:
            calibration_summary = await self.mtcalsys.run_calibration_sequence(
                sequence_name, exposure_metadata=dict()
            )
        finally:
            self.mtcalsys.mtcamera = None

        config_data = self.mtcalsys.get_calibration_configuration(sequence_name)
        wavelength = float(config_data["wavelength"])
        wavelength_width = float(config_data["wavelength_width"])
        wavelength_resolution = float(config_data["wavelength_resolution"])
        wavelength_start = wavelength - wavelength_width / 2.0
        wavelength_end = wavelength + wavelength_width / 2.0

        calibration_wavelengths = np.arange(
            wavelength_start, wavelength_end, wavelength_resolution
        )
        # expected_change_wavelegths_calls = [
        #     unittest.mock.call(
        #         wavelength=wavelength,
        #         timeout=self.mtcalsys.long_long_timeout
        #     )
        #     for wavelength in calibration_wavelengths
        # ]

        assert "sequence_name" in calibration_summary
        assert calibration_summary["sequence_name"] == sequence_name
        assert "steps" in calibration_summary
        assert len(calibration_summary["steps"]) == 50
        assert len(calibration_summary["steps"][0]["mtcamera_exposure_info"]) == len(
            config_data["exposure_times"]
        )
        for mtcamera_exposure_info in calibration_summary["steps"][0][
            "mtcamera_exposure_info"
        ].values():
            assert len(mtcamera_exposure_info["electrometer_exposure_result"]) == 1
        for wavelength in calibration_wavelengths:
            await self.mtcalsys.change_laser_wavelength(wavelength=wavelength)

        entries = await self.mtcalsys.exposure_log.get_entries()
        assert len(entries) == len(calibration_summary["steps"])
        assert all(e["status"] == "success" for e in entries)

    async def test_run_calibration_sequence_cbp(self) -> None:

        mock_lsst = ComCam(
            "FakeDomain", log=self.log, intended_usage=ComCamUsages.DryTest
        )
        mock_lsst.take_flats = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera = unittest.mock.AsyncMock()
        mock_lsst.rem.cccamera.evt_endSetFilter.next.configure_mock(filterName="g_6")
        mock_lsst.get_available_filters = unittest.mock.AsyncMock(
            return_value=["u_24,g_6,r_57,i_39,z_20"]
        )

        self.mtcalsys.mtcamera = mock_lsst

        try:
            calibration_summary = await self.mtcalsys.run_calibration_sequence(
                "cbp_g_leak_unittest", exposure_metadata=dict()
            )
        finally:
            self.mtcalsys.mtcamera = None

        config_data = self.mtcalsys.get_calibration_configuration("cbp_g_leak_unittest")
        wavelength = float(config_data["wavelength"])
        wavelength_width = float(config_data["wavelength_width"])
        wavelength_resolution = float(config_data["wavelength_resolution"])
        wavelength_start = wavelength - wavelength_width / 2.0
        wavelength_end = wavelength + wavelength_width / 2.0

        calibration_wavelengths = np.arange(
            wavelength_start, wavelength_end, wavelength_resolution
        )
        # expected_change_wavelegths_calls = [
        #     unittest.mock.call(
        #         wavelength=wavelength,
        #         timeout=self.mtcalsys.long_long_timeout
        #     )
        #     for wavelength in calibration_wavelengths
        # ]

        assert "sequence_name" in calibration_summary
        assert calibration_summary["sequence_name"] == "cbp_g_leak_unittest"
        assert "steps" in calibration_summary
        assert len(calibration_summary["steps"]) == 4
        assert len(calibration_summary["steps"][0]["mtcamera_exposure_info"]) == len(
            config_data["exposure_times"]
        )
        for mtcamera_exposure_info in calibration_summary["steps"][0][
            "mtcamera_exposure_info"
        ].values():
            assert len(mtcamera_exposure_info["electrometer_exposure_result"]) >= 1
        for wavelength in calibration_wavelengths:
            await self.mtcalsys.change_laser_wavelength(wavelength=wavelength)

        entries = await self.mtcalsys.exposure_log.get_entries()
        assert len(entries) == len(calibration_summary["steps"])
        assert all(e["status"] == "success" for e in entries)

    async def mock_cbp_parked_telemetry(
        self, flush: bool, timeout: float
    ) -> types.SimpleNamespace:
        await asyncio.sleep(1.0)
        return types.SimpleNamespace(parked=False)
