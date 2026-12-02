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

__all__ = ["MTCalsys", "MTCalsysUsages"]

import asyncio
import logging
import time
import typing
from dataclasses import dataclass

import numpy as np
from lsst.ts import salobj, utils

# TODO: (DM-46168) Revert workaround for TunableLaser XML changes
from lsst.ts.observatory.control.utils.enums import LaserOpticalConfiguration
from lsst.ts.xml.enums.TunableLaser import LaserDetailedState
from numpy.typing import NDArray

from ..base_calsys import BaseCalsys
from ..remote_group import Usages
from ..utils import CalibrationType
from . import LSSTCam


class MTCalsysUsages(Usages):
    """MTCalsys usages definition.

    Notes
    -----

    Additional usages definition:

    * Setup: Turn on TunableLaser and adjust the projector output with
            linear stage select. Enable other CSCs: LEDProjector, Linear
            Stages, Electrometers and FiberSpectrographs.
    * Configure: Adjust LEDProjector or TunableLaser depending on filter.
    * TakeFlat: Take flatfield image with MTCamera (ComCam or LSSTCam),
                Electrometer and FiberSpec
    * DryTest: Disable CSCs and unit tests
    """

    Setup = 1 << 3
    Configure = 1 << 4
    TakeFlat = 1 << 5

    def __iter__(self) -> typing.Iterator[int]:
        return iter(
            [
                self.All,
                self.StateTransition,
                self.MonitorState,
                self.MonitorHeartBeat,
                self.Setup,
                self.Configure,
                self.TakeFlat,
                self.DryTest,
            ]
        )


@dataclass
class MTCalsysExposure:
    """Store Exposure information for MTCalsys.

    Attributes
    ----------
    wavelength : float
        Wavelength of the calibration exposure, in nm.
    camera : float
        Camera exposure time, in sec.
    fiberspectrograph : float | None
        Fiber spectrograph exposure time, in sec.
        If None, skip fiber spectrograph acquisition.
    electrometer : float | None
        Electrometer exposure time, in sec.
        If None, skip electrometer acquisition.
    """

    wavelength: float
    camera: float
    fiberspectrograph_red: float | None
    fiberspectrograph_blue: float | None
    electrometer: float | None
    dacValue: float | None


class MTCalsys(BaseCalsys):
    """LSST Simonyi Telescope Calibration System.

    MTCalsys encapsulates core functionality from the following CSCs:
    TunableLaser, LEDProjector, LinearStage, Fiberspectrograph, Electrometer.

    Parameters
    ----------
    domain : `lsst.ts.salobj.Domain`
        Domain for remotes. If `None` create a domain.
    log : `logging.Logger`
        Optional logging class to be used for logging operations. If `None`,
        creates a new logger. Useful to use in salobj.BaseScript and allow
        logging in the class use the script logging.
    intended_usage: `int`
        Optional integer that maps to a list of intended operations. This is
        used to limit the resources allocated by the class by gathering some
        knowledge about the usage intention. By default allocates all
        resources.
    mtcamera: ComCam or LSSTCam
    """

    def __init__(
        self,
        domain: typing.Optional[salobj.Domain] = None,
        log: typing.Optional[logging.Logger] = None,
        intended_usage: typing.Optional[int] = None,
        mtcamera: typing.Optional[LSSTCam] = None,
    ) -> None:

        self.electrometer_projector_index = 103
        self.electrometer_cbp_index = 102
        self.electrometer_cbpcal_index = 101
        self.fiberspectrograph_blue_index = 102
        self.fiberspectrograph_red_index = 101
        self.linearstage_led_select_index = 102
        self.linearstage_led_focus_index = 101
        self.linearstage_laser_focus_index = 104
        self.linearstage_select_index = 103
        self.npulse_lookup = [
            ((None, 320.0), 1000),
            ((320.0, 340.0), 1000),
            ((340.0, 360.0), 1000),
            ((360.0, 380.0), 475),
            ((380.0, 400.0), 337),
            ((400.0, 420.0), 231),
            ((420.0, 440.0), 153),
            ((440.0, 460.0), 224),
            ((460.0, 480.0), 259),
            ((480.0, 500.0), 317),
            ((500.0, 520.0), 571),
            ((520.0, 535.0), 556),
            ((535.0, 537.0), 1000),
            ((537.0, 539.0), 1000),
            ((539.0, 540.0), 1000),
            ((540.0, 541.0), 1000),
            ((541.0, 543.0), 1000),
            ((543.0, 545.0), 1000),
            ((545.0, 547.0), 1000),
            ((547.0, 549.0), 1000),
            ((549.0, 551.0), 1000),
            ((551.0, 553.0), 1000),
            ((553.0, 555.0), 1000),
            ((555.0, 557.0), 1000),
            ((557.0, 559.0), 1000),
            ((559.0, 560.0), 1000),
            ((560.0, 561.0), 1000),
            ((561.0, 563.0), 1000),
            ((563.0, 565.0), 1000),
            ((565.0, 570.0), 1000),
            ((570.0, 575.0), 1000),
            ((575.0, 580.0), 1000),
            ((580.0, 585.0), 1000),
            ((585.0, 590.0), 1000),
            ((590.0, 595.0), 1000),
            ((595.0, 600.0), 1000),
            ((600.0, 605.0), 1000),
            ((605.0, 610.0), 1000),
            ((610.0, 615.0), 1000),
            ((615.0, 620.0), 1000),
            ((620.0, 625.0), 1000),
            ((625.0, 630.0), 1000),
            ((630.0, 635.0), 1000),
            ((635.0, 640.0), 1000),
            ((640.0, 645.0), 1000),
            ((645.0, 650.0), 1000),
            ((650.0, 655.0), 1000),
            ((655.0, 660.0), 1000),
            ((660.0, 665.0), 1000),
            ((665.0, 667.0), 1000),
            ((667.0, 669.0), 1000),
            ((669.0, 670.0), 142),
            ((670.0, 671.0), 89),
            ((671.0, 673.0), 73),
            ((673.0, 675.0), 44),
            ((675.0, 677.0), 33),
            ((677.0, 679.0), 27),
            ((679.0, 680.0), 21),
            ((680.0, 681.0), 17),
            ((681.0, 683.0), 19),
            ((683.0, 685.0), 29),
            ((685.0, 687.0), 45),
            ((687.0, 689.0), 38),
            ((689.0, 691.0), 39),
            ((691.0, 693.0), 29),
            ((693.0, 695.0), 29),
            ((695.0, 697.0), 21),
            ((697.0, 699.0), 17),
            ((699.0, 700.0), 15),
            ((700.0, 701.0), 12),
            ((701.0, 703.0), 12),
            ((703.0, 705.0), 11),
            ((705.0, 710.0), 10),
            ((710.0, 715.0), 10),
            ((715.0, 720.0), 10),
            ((720.0, 725.0), 9),
            ((725.0, 730.0), 9),
            ((730.0, 735.0), 9),
            ((735.0, 740.0), 9),
            ((740.0, 745.0), 9),
            ((745.0, 750.0), 9),
            ((750.0, 755.0), 8),
            ((755.0, 760.0), 8),
            ((760.0, 765.0), 9),
            ((765.0, 770.0), 9),
            ((770.0, 775.0), 9),
            ((775.0, 780.0), 9),
            ((780.0, 785.0), 9),
            ((785.0, 790.0), 10),
            ((790.0, 795.0), 10),
            ((795.0, 800.0), 10),
            ((800.0, 802.0), 9),
            ((802.0, 804.0), 9),
            ((804.0, 806.0), 9),
            ((806.0, 808.0), 9),
            ((808.0, 810.0), 9),
            ((810.0, 812.0), 9),
            ((812.0, 814.0), 9),
            ((814.0, 816.0), 9),
            ((816.0, 818.0), 8),
            ((818.0, 820.0), 9),
            ((820.0, 822.0), 8),
            ((822.0, 824.0), 9),
            ((824.0, 826.0), 9),
            ((826.0, 828.0), 10),
            ((828.0, 830.0), 9),
            ((830.0, 832.0), 9),
            ((832.0, 834.0), 9),
            ((834.0, 835.0), 9),
            ((835.0, 836.0), 9),
            ((836.0, 838.0), 9),
            ((838.0, 840.0), 9),
            ((840.0, 845.0), 9),
            ((845.0, 850.0), 10),
            ((850.0, 855.0), 10),
            ((855.0, 860.0), 10),
            ((860.0, 865.0), 10),
            ((865.0, 870.0), 10),
            ((870.0, 875.0), 11),
            ((875.0, 880.0), 10),
            ((880.0, 885.0), 11),
            ((885.0, 890.0), 11),
            ((890.0, 895.0), 11),
            ((895.0, 900.0), 10),
            ((900.0, 905.0), 11),
            ((905.0, 907.0), 10),
            ((907.0, 909.0), 10),
            ((909.0, 910.0), 10),
            ((910.0, 911.0), 10),
            ((911.0, 912.0), 10),
            ((912.0, 913.0), 11),
            ((913.0, 914.0), 10),
            ((914.0, 915.0), 11),
            ((915.0, 916.0), 11),
            ((916.0, 917.0), 11),
            ((917.0, 918.0), 11),
            ((918.0, 919.0), 11),
            ((919.0, 920.0), 11),
            ((920.0, 921.0), 11),
            ((921.0, 922.0), 11),
            ((922.0, 923.0), 12),
            ((923.0, 924.0), 12),
            ((924.0, 925.0), 11),
            ((925.0, 926.0), 11),
            ((926.0, 927.0), 11),
            ((927.0, 928.0), 11),
            ((928.0, 929.0), 11),
            ((929.0, 930.0), 11),
            ((930.0, 931.0), 11),
            ((931.0, 932.0), 11),
            ((932.0, 933.0), 11),
            ((933.0, 934.0), 11),
            ((934.0, 935.0), 11),
            ((935.0, 936.0), 10),
            ((936.0, 937.0), 11),
            ((937.0, 938.0), 11),
            ((938.0, 939.0), 11),
            ((939.0, 940.0), 11),
            ((940.0, 941.0), 12),
            ((941.0, 943.0), 11),
            ((943.0, 945.0), 11),
            ((945.0, 950.0), 11),
            ((950.0, 955.0), 12),
            ((955.0, 960.0), 12),
            ((960.0, 965.0), 12),
            ((965.0, 970.0), 14),
            ((970.0, 975.0), 14),
            ((975.0, 980.0), 15),
            ((980.0, 985.0), 18),
            ((985.0, 990.0), 17),
            ((990.0, 995.0), 19),
            ((995.0, 1000.0), 21),
            ((1000.0, 1005.0), 20),
            ((1005.0, 1010.0), 21),
            ((1010.0, 1015.0), 23),
            ((1015.0, 1020.0), 22),
            ((1020.0, 1025.0), 24),
            ((1025.0, 1030.0), 27),
            ((1030.0, 1035.0), 29),
            ((1035.0, 1040.0), 31),
            ((1040.0, 1045.0), 36),
            ((1045.0, 1050.0), 40),
            ((1050.0, 1055.0), 41),
            ((1055.0, 1060.0), 46),
            ((1060.0, 1065.0), 54),
            ((1065.0, 1070.0), 68),
            ((1070.0, 1075.0), 72),
            ((1075.0, 1080.0), 82),
            ((1080.0, 1085.0), 99),
            ((1085.0, 1090.0), 113),
            ((1090.0, 1095.0), 138),
            ((1095.0, 1100.0), 162),
            ((1100.0, 1105.0), 173),
            ((1105.0, 1110.0), 178),
            ((1110.0, 1115.0), 184),
            ((1115.0, 1120.0), 186),
            ((1120.0, 1140.0), 208),
            ((1140.0, 1160.0), 349),
            ((1160.0, 1180.0), 613),
            ((1180.0, 1200.0), 1000),
            ((1200.0, 1220.0), 1000),
            ((1220.0, None), 1000),
        ]
        super().__init__(
            components=[
                "TunableLaser",
                "LEDProjector",
                "CBP",
                f"FiberSpectrograph:{self.fiberspectrograph_blue_index}",
                f"FiberSpectrograph:{self.fiberspectrograph_red_index}",
                f"Electrometer:{self.electrometer_cbp_index}",
                f"Electrometer:{self.electrometer_cbpcal_index}",
                f"Electrometer:{self.electrometer_projector_index}",
                f"LinearStage:{self.linearstage_led_select_index}",
                f"LinearStage:{self.linearstage_led_focus_index}",
                f"LinearStage:{self.linearstage_laser_focus_index}",
                f"LinearStage:{self.linearstage_select_index}",
            ],
            domain=domain,
            log=log,
            intended_usage=intended_usage,
        )

        self.mtcamera = mtcamera
        self.linearstage_projector_locations = {"led": 9.96, "laser": 79.96}
        self.led_rest_position = 90.0  # mm
        self.linearstage_projector_pos_tolerance = 0.2
        self.led_focus_axis = 2
        self.linearstage_axis = 0
        self.use_electrometer: bool = True
        self.electrometers = {
            "flatfield": self.electrometer_projector_index,
            "cbp": self.electrometer_cbp_index,
            "cbpcal": self.electrometer_cbpcal_index,
        }
        self.electrometer_names: list[str] | None = None
        self.use_fiberspectrograph_blue: bool = False
        self.use_fiberspectrograph_red: bool = False

        self.laser_enclosure_temp = 20.0  # C
        self.laser_warmup = 20.0  # sec
        self.stage_homing_timeout = 60.0  # sec

        self.exptime_dict: dict[str, float] = dict(
            camera=0.0,
            electrometer=0.0,
            fiberspectrograph=0.0,
        )

    async def is_ready_for_flats(self) -> bool:
        """Designates if the calibration hardware is in a state
        to take flats.
        """
        # TODO (DM-44310): Implement method to check that the
        # system is ready for flats.
        return True

    async def setup_calsys(self, sequence_name: str) -> None:
        """Setup the calibration system.

        If monochromatic flats, check that laser can be enabled,
        check temperature, and turn on laser to warm up.
        Move linearstage_select to correct location for
        Mono or Whitelight flats. If Monochromatic flats
        make sure that LED stage is in the correct place.

        Parameters
        ----------
        sequence_name : `str`
            name of the type of configuration you will run, which is saved
            in the configuration.yaml files

        """
        config_data = self.get_calibration_configuration(sequence_name)

        calibration_type = getattr(CalibrationType, str(config_data["calib_type"]))

        if self.use_electrometer:
            electrometer_names = []
            for name, index in self.electrometers.items():
                if config_data[f"use_{name}_electrometer"]:
                    electrometer_names.append(f"electrometer_{index}")

            if len(electrometer_names) > 0:
                self.electrometer_names = electrometer_names

            await self.setup_electrometers(
                mode=str(config_data["electrometer_mode"]),
                range=float(config_data["electrometer_range"]),
                integration_time=float(config_data["electrometer_integration_time"]),
                electrometer_names=self.electrometer_names,
            )

        if calibration_type == CalibrationType.CBP:
            if config_data["use_cbp"]:
                await self.setup_cbp(
                    azimuth=config_data["cbp_azimuth"],
                    elevation=config_data["cbp_elevation"],
                    mask=config_data["cbp_mask"],
                    focus=config_data["cbp_focus"],
                    rotation=config_data["cbp_rotation"],
                )

            await self.setup_laser(
                config_data["laser_mode"],
                config_data["wavelength"],
                config_data["optical_configuration"],
                use_projector=False,
            )
            await self.laser_start_propagate()

        else:

            # Home all linear stages.
            await self.linearstage_projector_select.cmd_getHome.set_start(
                axis=self.linearstage_axis, timeout=self.stage_homing_timeout
            )
            await self.linearstage_led_select.cmd_getHome.set_start(
                axis=self.linearstage_axis, timeout=self.long_timeout
            )
            led_focus_home = self.linearstage_led_focus.cmd_getHome.set_start(
                axis=self.led_focus_axis, timeout=self.stage_homing_timeout
            )

            laser_focus_home = self.linearstage_laser_focus.cmd_getHome.set_start(
                axis=self.linearstage_axis, timeout=self.stage_homing_timeout
            )

            await asyncio.gather(led_focus_home, laser_focus_home)

            # Move LED Select stage to a safe position
            self.log.debug("Moving LED select stage to safe position.")
            await self.linearstage_led_select.cmd_moveAbsolute.set_start(
                distance=self.led_rest_position,
                axis=self.linearstage_axis,
                timeout=self.long_timeout,
            )

            if calibration_type == CalibrationType.WhiteLight:
                self.log.debug(
                    "Moving vertical projector selection stage to LED position"
                )
                await self.linearstage_projector_select.cmd_moveAbsolute.set_start(
                    distance=self.linearstage_projector_locations["led"],
                    axis=self.linearstage_axis,
                    timeout=self.long_timeout,
                )
                await self.rem.ledprojector.cmd_adjustAllDACPower.set_start(
                    dacValue=config_data.get("dac_value")
                )
            else:
                self.log.debug(
                    "Moving vertical projector selection stage to Laser position"
                )
                await self.linearstage_projector_select.cmd_moveAbsolute.set_start(
                    distance=self.linearstage_projector_locations["laser"],
                    axis=self.linearstage_axis,
                    timeout=self.long_timeout,
                )
                await self.setup_laser(
                    config_data["laser_mode"],
                    config_data["wavelength"],
                    config_data["optical_configuration"],
                )
                await self.laser_start_propagate()

    async def setup_cbp(
        self,
        azimuth: float,
        elevation: float,
        mask: int | None = None,
        focus: float | None = None,
        rotation: float | None = None,
    ) -> None:
        """Perform all steps for preparing the CBP for measurements.
        Parameters
        ----------
        azimuth : `float`
            Azimuth of CBP in degrees
        elevation : `float`
            Elevation of CBP in degrees
        mask : `int`
            Mask number to use
        focus: `float`
            Focus position in um
        rotation: `int`
            Rotator position of mask in degrees
            Default 0
        """

        self.log.info("Beginning CBP setup")

        cbp_parked = await self.rem.cbp.tel_parked.next(
            flush=True, timeout=self.long_timeout
        )
        if cbp_parked.parked:
            self.log.info("CBP currently parked, unparking...")
            await self.rem.cbp.cmd_unpark.start(
                timeout=self.long_timeout,
                wait_done=False,
            )
            time_start = utils.current_tai()
            while cbp_parked.parked:
                cbp_parked = await self.rem.cbp.tel_parked.next(
                    flush=True, timeout=self.long_timeout
                )
                self.log.debug(f"CBP parked {cbp_parked.parked}.")
                unpark_delay = utils.current_tai() - time_start
                if unpark_delay > self.long_long_timeout:
                    raise TimeoutError(f"CBP did not unparked after {unpark_delay}s.")

        self.log.debug(f"Setting CBP az and el to {azimuth} and {elevation}")
        await self.rem.cbp.cmd_move.set_start(
            azimuth=azimuth,
            elevation=elevation,
            timeout=self.long_long_timeout,
        )
        if focus is not None:
            self.log.debug(f"Setting focus to {focus}")
            await self.rem.cbp.cmd_setFocus.set_start(
                focus=focus, timeout=self.long_long_timeout
            )
        if mask is not None:
            self.log.debug(f"Setting mask to {mask}")
            await self.rem.cbp.cmd_changeMask.set_start(
                mask=str(mask), timeout=self.long_long_timeout
            )
        if rotation is not None:
            self.log.debug(f"Setting mask rotation to {rotation}")
            await self.rem.cbp.cmd_changeMaskRotation.set_start(
                mask_rotation=rotation, timeout=self.long_long_timeout
            )
        self.log.info("Done setting up CBP")

    async def park_projector(self) -> None:
        """Put the LEDProjector into a safe state and turn off all LEDs.
        This will not turn off the TunableLaser
        """
        # Move vertical and LED Select stages to a safe position (not Home)
        await self.linearstage_led_select.cmd_moveAbsolute.set_start(
            distance=self.led_rest_position,
            axis=self.linearstage_axis,
            timeout=self.long_timeout,
        )
        await self.linearstage_projector_select.cmd_moveAbsolute.set_start(
            distance=self.linearstage_projector_locations["led"],
            axis=self.linearstage_axis,
            timeout=self.long_timeout,
        )
        # Home the focus stages
        led_focus_home = self.linearstage_led_focus.cmd_getHome.set_start(
            axis=self.led_focus_axis, timeout=self.stage_homing_timeout
        )

        laser_focus_home = self.linearstage_laser_focus.cmd_getHome.set_start(
            axis=self.linearstage_axis, timeout=self.stage_homing_timeout
        )

        await asyncio.gather(led_focus_home, laser_focus_home)
        # Turn off the LEDs
        await self.rem.ledprojector.cmd_switchAllOff.start(
            timeout=self.long_timeout,
        )

    def calculate_laser_focus_location(self, wavelength: float = 500.0) -> float:
        """Calculates the location of the linear stage that provides the focus
        for the laser projector. This location is dependent on the
        wavelength of the laser.

        Parameters
        ----------
        wavelength : `float`
            wavelength of the laser projector in nm
            Default 500.0

        Returns
        ------
        location of the linear stage for the laser projector focus in mm

        """
        laser_focus_offset = 17.343
        a = 77.092
        b = 0.005
        c = 39.048
        separation = a * np.exp(-(b * float(wavelength))) + c
        return separation - laser_focus_offset

    async def change_laser_wavelength(
        self,
        wavelength: float,
        use_projector: bool = True,
    ) -> None:
        """Change the TunableLaser wavelength setting

        Parameters
        ----------
        wavelength : `float`
            wavelength of the laser in nm
        use_projector : `bool`
            identifies if you are using the projector while
            changing the wavelength.
            Default True
        """
        await self.rem.tunablelaser.cmd_changeWavelength.set_start(
            wavelength=wavelength, timeout=self.long_long_timeout
        )
        if use_projector:
            laser_focus_location = self.calculate_laser_focus_location(wavelength)
            await self.linearstage_laser_focus.cmd_moveAbsolute.set_start(
                distance=laser_focus_location,
                axis=self.linearstage_axis,
                timeout=self.long_long_timeout,
            )

    async def change_laser_optical_configuration(
        self, optical_configuration: LaserOpticalConfiguration
    ) -> None:
        """Change the output of the laser.

        Parameters
        ----------
        optical_configuration : LaserOpticalConfiguration
        """
        assert optical_configuration in list(LaserOpticalConfiguration)

        current_configuration = (
            await self.rem.tunablelaser.evt_opticalConfiguration.aget()
        )
        if current_configuration.configuration != optical_configuration:
            self.log.debug(
                f"Changing optical configuration from {current_configuration} to {optical_configuration}"
            )
            await self.rem.tunablelaser.cmd_setOpticalConfiguration.set_start(
                configuration=optical_configuration, timeout=self.long_timeout
            )

        else:
            self.log.debug("Laser Optical Configuration already in place.")

    async def setup_laser(
        self,
        mode: LaserDetailedState,
        wavelength: float,
        optical_configuration: LaserOpticalConfiguration = LaserOpticalConfiguration.SCU,
        use_projector: bool = True,
    ) -> None:
        """Perform all steps for preparing the laser for monochromatic flats.
        This includes confirming that the thermal system is
        turned on and set at the right temperature. It also checks
        the interlockState to confirm it's ready to propagate.

        Parameters
        ----------
        mode : LaserDetailedState
            Mode of the TunableLaser
            Options: CONTINUOUS, BURST
        wavelength : `float`
            Wavelength fo the laser in nm
        optical_configuration : LaserOpticalConfiguration
            Output of laser
            Default LaserOpticalConfiguration.SCU
        use_projector : `bool`
            identifies if you are using the projector while
            changing the wavelength
            Default True
        """
        # TO-DO: DM-45693 implement thermal system checks

        if mode in {
            LaserDetailedState.NONPROPAGATING_CONTINUOUS_MODE,
            LaserDetailedState.PROPAGATING_CONTINUOUS_MODE,
        }:
            await self.rem.tunablelaser.cmd_setContinuousMode.start(
                timeout=self.long_timeout
            )
        elif mode in {
            LaserDetailedState.NONPROPAGATING_BURST_MODE,
            LaserDetailedState.PROPAGATING_BURST_MODE,
        }:
            await self.rem.tunablelaser.cmd_setBurstMode.set_start(
                count=1,
                timeout=self.long_timeout,
            )
        else:
            raise RuntimeError(
                f"{mode} not an acceptable LaserDetailedState [CONTINOUS, BURST, TRIGGER]"
            )

        await self.change_laser_optical_configuration(optical_configuration)
        await self.change_laser_wavelength(wavelength, use_projector)

    async def get_projector_setup(
        self,
    ) -> tuple[str, float, float, float, str]:
        """Get configuration of flatfield projector largely for
        debugging purposes

        Return
        ------
            tuple:
                projector_location: whether or not the vertical stage is
                aligned with led or laser output or neither
                led_location: which LED system is aligned with teh optical path
                led_focus: value of the led focus stage
                laser_focus: value of the laser focus stage
                led_state: shows whether LEDs are ON/OFF
        """

        select_location = await self.linearstage_projector_select.tel_position.next(
            flush=True
        )
        self.log.debug(select_location)
        led_location = await self.linearstage_led_select.tel_position.next(flush=True)
        led_focus = await self.linearstage_led_focus.tel_position.next(flush=True)
        laser_focus = await self.linearstage_laser_focus.tel_position.next(flush=True)
        led_state = await self.rem.ledprojector.evt_ledState.aget(
            timeout=self.fast_timeout
        )

        for location, value in self.linearstage_projector_locations.items():
            if (
                abs(float(select_location.position[0]) - float(value))
                < self.linearstage_projector_pos_tolerance
            ):
                projector_location = location
            else:
                projector_location = "misaligned"

        self.log.info(
            f"Projector Location is {projector_location}, {select_location.position[0]} \n"
            f"LED Location stage pos @: {led_location.position[0]}], \n"
            f"LED Focus stage pos @: {led_focus.position[0]}, \n"
            f"LED State stage pos @: {led_state}, \n"
            f"Laser Focus stage pos @: {laser_focus.position[0]}"
        )

        return (
            projector_location,
            float(led_location.position[0]),
            float(led_focus.position[0]),
            float(laser_focus.position[0]),
            str(led_state),
        )

    async def _safe_aget(
        self,
        coro: typing.Any,
        name: str,
    ) -> typing.Any:
        try:
            return await coro
        except Exception as e:
            self.log.warning(f"Failed to get {name}: {e}")
            return None

    async def get_laser_parameters(self) -> tuple:
        """Get tunable laser configuration parameters.

        Returns
        -------
        tuple
            Tuple containing:

            - optical configuration
            - wavelength
            - interlock state
            - burst mode state
            - continuous mode state

            Each entry may be of type `Any` or `None`. A value of `None`
            indicates that the corresponding `.aget()` call failed or timed
            out.

            This fault-tolerant behavior is required because the TunableLaser
            CSC does not always publish all expected events.
        """

        return tuple(
            await asyncio.gather(
                self._safe_aget(
                    self.rem.tunablelaser.evt_opticalConfiguration.aget(
                        timeout=self.long_timeout
                    ),
                    "optical configuration",
                ),
                self._safe_aget(
                    self.rem.tunablelaser.evt_wavelengthChanged.aget(
                        timeout=self.long_timeout
                    ),
                    "wavelength",
                ),
                self._safe_aget(
                    self.rem.tunablelaser.evt_interlockState.aget(
                        timeout=self.long_timeout
                    ),
                    "interlock state",
                ),
                self._safe_aget(
                    self.rem.tunablelaser.evt_burstModeSet.aget(
                        timeout=self.long_timeout
                    ),
                    "burst mode",
                ),
                self._safe_aget(
                    self.rem.tunablelaser.evt_continuousModeSet.aget(
                        timeout=self.long_timeout
                    ),
                    "continuous mode",
                ),
            )
        )

    async def laser_start_propagate(self) -> None:
        """Start the propagation of the Tunable Laser"""

        self.rem.tunablelaser.evt_detailedState.flush()

        laser_state = await self.rem.tunablelaser.evt_detailedState.aget(
            timeout=self.long_timeout
        )
        self.log.debug(f"HERE: {laser_state.detailedState}")

        if laser_state.detailedState not in {
            LaserDetailedState.PROPAGATING_CONTINUOUS_MODE,
            LaserDetailedState.PROPAGATING_BURST_MODE,
        }:
            try:
                await self.rem.tunablelaser.cmd_startPropagateLaser.start(
                    timeout=self.laser_warmup
                )
                laser_state = await self.rem.tunablelaser.evt_detailedState.next(
                    flush=False, timeout=self.long_timeout
                )
                self.log.info(f"Laser state: {laser_state.detailedState}")
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Tunable Laser did not start propagating when commanded"
                )

    async def laser_stop_propagate(self) -> None:
        """Stop the propagation of the Tunable Laser"""

        laser_state = await self.rem.tunablelaser.evt_detailedState.next(
            flush=False, timeout=self.long_timeout
        )

        if laser_state.detailedState not in {
            LaserDetailedState.NONPROPAGATING_CONTINUOUS_MODE,
            LaserDetailedState.NONPROPAGATING_BURST_MODE,
        }:
            try:
                await self.rem.tunablelaser.cmd_stopPropagateLaser.start(
                    timeout=self.laser_warmup
                )
                laser_state = await self.rem.tunablelaser.evt_detailedState.next(
                    flush=False, timeout=self.long_timeout
                )
                self.log.info(f"Laser state: {laser_state.detailedState}")
            except asyncio.TimeoutError:
                raise RuntimeError(
                    "Tunable Laser did not stop propagating when commanded"
                )

    def get_npulse_for_wavelength(self, wavelength: float) -> int:
        """Return npulse value for a given wavelength based on defined ranges.

        Parameters
        ----------
        wavelength : float
            The wavelength in nanometers.

        Returns
        -------
        int
            The corresponding npulse value.
        """

        for (low, high), npulse in self.npulse_lookup:
            if (low is None or wavelength >= low) and (
                high is None or wavelength < high
            ):
                return npulse
        return 0

    async def take_bursts(
        self,
        nburst: int = 5,
        delay_before: float = 5,
        delay_after: float = 5,
        wait_time: float = 10,
    ) -> None:
        """Take pulsed bursts with the laser

        Parameters
        ----------
        nburst : 'int`
            number of bursts
        delay_before : 'float`
            delay before pulse
        delay_after : 'float`
            delay after pulse
        wait_time : 'float`
            wait time before pulse train

        """
        await asyncio.sleep(wait_time)
        await asyncio.sleep(delay_before)
        for n in range(nburst):
            await asyncio.sleep(delay_before)
            await self.rem.tunablelaser.cmd_triggerBurst.start()
            await asyncio.sleep(delay_after)
        await asyncio.sleep(delay_after)

    async def prepare_for_flat(self, sequence_name: str) -> None:
        """Configure the Projector and/or Laser for calibrations

        Parameters
        ----------
        sequence_name : `str`
            name of the type of configuration you will run, which is saved
            in the configuration.yaml files

        Raises
        ------
        RuntimeError:

        """
        config_data = self.get_calibration_configuration(sequence_name)

        calibration_type = getattr(CalibrationType, str(config_data["calib_type"]))

        task_setup_camera = (
            self.mtcamera.setup_instrument(
                filter=config_data["mtcamera_filter"],
            )
            if self.mtcamera is not None and config_data["use_camera"]
            else utils.make_done_future()
        )
        if self.mtcamera is None and config_data["use_camera"]:
            raise RuntimeError(
                f"MTCamera is not defined but {sequence_name} requires it. "
                "Make sure you are instantiating LSSTCam and passing it to MTCalsys."
            )

        if calibration_type == CalibrationType.WhiteLight:
            # Turn off all LEDs
            await self.rem.ledprojector.cmd_switchAllOff.start(
                timeout=self.long_timeout,
            )

            # Confirm that Projector selection is at the LED location
            vertical_pos = await self.linearstage_projector_select.tel_position.next(
                flush=True, timeout=self.long_timeout
            )
            if vertical_pos.position[0] != self.linearstage_projector_locations["led"]:
                self.log.info("Projector select stage is not aligned with LED position")
                await self.linearstage_projector_select.cmd_moveAbsolute.set_start(
                    distance=self.linearstage_projector_locations["led"],
                    axis=self.linearstage_axis,
                    timeout=self.long_timeout,
                )

            # Move stages to properly align the selected LED and focus
            task_select_led = self.linearstage_led_select.cmd_moveAbsolute.set_start(
                distance=config_data.get("led_location"),
                axis=self.linearstage_axis,
                timeout=self.long_long_timeout,
            )
            task_adjust_led_focus = (
                self.linearstage_led_focus.cmd_moveAbsolute.set_start(
                    distance=config_data.get("led_focus"),
                    axis=self.led_focus_axis,
                    timeout=self.long_long_timeout,
                )
            )
            task_adjust_led_level = (
                self.rem.ledprojector.cmd_adjustAllDACPower.set_start(
                    dacValue=config_data.get("dac_value"),
                    timeout=self.long_timeout,
                )
            )

            led_names: typing.Iterable[str] = config_data.get("led_name", [])
            task_turn_led_on = self.rem.ledprojector.cmd_switchOn.set_start(
                serialNumbers=",".join(led_names),
                timeout=self.long_timeout,
            )

            results = await asyncio.gather(
                task_select_led,
                task_adjust_led_focus,
                task_adjust_led_level,
                task_turn_led_on,
                task_setup_camera,
                return_exceptions=True,
            )
            _ = await self.get_projector_setup()

            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    self.log.info(
                        f"Task {i} raised an exception: {type(result).__name__}: {result}"
                    )

                    raise result

        elif calibration_type == CalibrationType.Mono:
            wavelengths = [400.0]  # function of filter_name
            task_select_wavelength = self.change_laser_wavelength(
                wavelength=wavelengths[0]
            )

            await asyncio.gather(task_select_wavelength, task_setup_camera)
            _ = await self.get_projector_setup()

        elif calibration_type == CalibrationType.CBP:
            wavelengths = [400.0]  # function of filter_name
            task_select_wavelength = self.change_laser_wavelength(
                wavelength=wavelengths[0], use_projector=False
            )

            await asyncio.gather(task_select_wavelength, task_setup_camera)

    async def run_calibration_sequence(
        self, sequence_name: str, exposure_metadata: dict
    ) -> dict:
        """Perform full calibration sequence, taking flats with the
        camera and all ancillary instruments.


        Parameters
        ----------
        sequence_name : `str`
            Name of the calibration sequence to execute.

        Returns
        -------
        calibration_summary : `dict`
            Dictionary with summary information about the sequence.
        """
        calibration_summary: dict = dict(
            steps=[],
            sequence_name=sequence_name,
        )

        config_data = self.get_calibration_configuration(sequence_name)
        calibration_type = getattr(CalibrationType, str(config_data["calib_type"]))

        if calibration_type == CalibrationType.WhiteLight:
            calibration_wavelengths = np.array([float(config_data["wavelength"])])
        else:

            if config_data["set_wavelength_range"]:
                wavelength = float(config_data["wavelength"])
                wavelength_width = float(config_data["wavelength_width"])
                wavelength_resolution = float(config_data["wavelength_resolution"])
                wavelength_start = wavelength - wavelength_width / 2.0
                wavelength_end = wavelength + wavelength_width / 2.0

                calibration_wavelengths = np.arange(
                    wavelength_start, wavelength_end, wavelength_resolution
                )

            else:
                calibration_wavelengths = config_data["wavelength_list"]

        exposure_table = await self.calculate_optimized_exposure_times(
            wavelengths=calibration_wavelengths, config_data=config_data
        )
        self.log.debug(f"Exposure Table: {exposure_table}")
        for i, exposure in enumerate(exposure_table):
            self.log.debug(
                f"Performing {calibration_type.name} calibration with {exposure.wavelength=}."
            )

            _exposure_metadata = exposure_metadata.copy()
            if "group_id" in _exposure_metadata:
                _exposure_metadata["group_id"] += f"#{i+1}"

            mtcamera_exposure_info: dict = dict()

            npulse = 0
            if (
                calibration_type == CalibrationType.CBP
                and int(config_data["laser_mode"]) == 4
            ):
                npulse = self.get_npulse_for_wavelength(wavelength=exposure.wavelength)
                self.log.debug(f"Number of pulses is {npulse}")
                await self.rem.tunablelaser.cmd_setBurstMode.set_start(
                    count=int(npulse)
                )

            self.log.debug("Taking data sequence.")
            if calibration_type == CalibrationType.Mono:
                await self.change_laser_wavelength(wavelength=exposure.wavelength)
                exposure_info = await self._take_data(
                    mtcamera_exptime=exposure.camera,
                    mtcamera_filter=str(config_data["mtcamera_filter"]),
                    exposure_metadata=_exposure_metadata,
                    calibration_type=calibration_type,
                    fiber_spectrum_red_exposure_time=exposure.fiberspectrograph_red,
                    fiber_spectrum_blue_exposure_time=exposure.fiberspectrograph_blue,
                    electrometer_exposure_time=exposure.electrometer,
                    nburst=config_data["nburst"],
                    laser_mode=config_data["laser_mode"],
                )

            elif calibration_type == CalibrationType.CBP:
                if config_data["use_camera"] is False:
                    self.mtcamera = None
                await self.change_laser_wavelength(
                    wavelength=exposure.wavelength,
                    use_projector=False,
                )
                if exposure.wavelength < 410:
                    camera_exposure_time = exposure.camera + 8
                    if exposure.electrometer is not None:
                        electrometer_exposure_time = exposure.electrometer + 8
                    else:
                        electrometer_exposure_time = None
                else:
                    camera_exposure_time = exposure.camera
                    electrometer_exposure_time = exposure.electrometer
                exposure_info = await self._take_data(
                    mtcamera_exptime=camera_exposure_time,
                    mtcamera_filter=str(config_data["mtcamera_filter"]),
                    exposure_metadata=_exposure_metadata,
                    calibration_type=calibration_type,
                    fiber_spectrum_red_exposure_time=exposure.fiberspectrograph_red,
                    fiber_spectrum_blue_exposure_time=exposure.fiberspectrograph_blue,
                    electrometer_exposure_time=electrometer_exposure_time,
                    nburst=config_data["nburst"],
                    laser_mode=config_data["laser_mode"],
                    sequence_name=sequence_name,
                    wavelength=int(exposure.wavelength),
                    wait_time=config_data["laser_wait_time"],
                    delay_after=float(round(1 + npulse / 1000, 2)),
                    cbp_cal=config_data["use_cbpcal_electrometer"],
                )
            else:
                self.log.info("Calibration Type is WhiteLight")
                await self.rem.ledprojector.cmd_adjustAllDACPower.set_start(
                    dacValue=exposure.dacValue
                )
                exposure_info = await self._take_data(
                    mtcamera_exptime=exposure.camera,
                    mtcamera_filter=str(config_data["mtcamera_filter"]),
                    calibration_type=calibration_type,
                    exposure_metadata=_exposure_metadata,
                    fiber_spectrum_red_exposure_time=exposure.fiberspectrograph_red,
                    fiber_spectrum_blue_exposure_time=exposure.fiberspectrograph_blue,
                    electrometer_exposure_time=exposure.electrometer,
                )

            mtcamera_exposure_info.update(exposure_info)

            step = dict(
                wavelength=exposure.wavelength,
                dacValue=exposure.dacValue,
                mtcamera_exposure_info=mtcamera_exposure_info,
            )

            calibration_summary["steps"].append(step)
        return calibration_summary

    def generate_random_exposure_times(
        self,
        samples_per_bin: list[int],
        bin_edges: list[list[float]],
        bin_dac_values: list[float],
        random_seed: int | None,
    ) -> tuple[list[float], list[float]]:
        """
        Generate a list of random exposure times based on bin edges and the
        number of samples per bin.
        Parameters
        ----------
        samples_per_bin : list of int
            The number of random samples to generate within each bin.
        bin_edges : list of float
            List of bin edges, with each element having a min and max value.
            Each element must contain two values
        bin_dac_values : list of float
            List of dac values for each exposure bin
        random_seed : int
            Integer value that determines the randomization of the samples
        Returns
        -------
        exposure_times : `list`
            A list of random exposure times, rounded to 1 decimal place.
            The length of the list will be: (len(bin_edges) - 1) *
            samples_per_bin.
        ptc_dac_values : `list`
        Raises
        ------
        ValueError
            If fewer than two bin edges are provided.
        """
        exposure_times_list: list[NDArray[np.float_]] = []
        bin_edges = np.array(bin_edges, dtype=float)
        self.log.info(f"Random Seed for PTC: {random_seed}")
        self.log.debug(f"Bin Edges: {bin_edges}")
        self.log.debug(f"Dac Values: {bin_dac_values}")
        assert len(bin_dac_values) == len(bin_edges)

        for i, bin_ in enumerate(bin_edges):
            if len(bin_) < 2:
                raise ValueError(
                    "At least two bin edges are required to define one bin."
                )
            rng = np.random.RandomState(seed=random_seed)
            samples = rng.uniform(low=bin_[0], high=bin_[1], size=samples_per_bin[i])
            samples = np.round(samples, 1)
            paired = np.column_stack(
                (samples, np.full(samples_per_bin[i], bin_dac_values[i]))
            )
            exposure_times_list.append(paired)

        exposure_times: NDArray[np.float_] = np.vstack(exposure_times_list)
        rng.shuffle(exposure_times)
        self.log.debug(exposure_times)
        return exposure_times[:, 0].tolist(), exposure_times[:, 1].tolist()

    def get_calibration_configuration(self, name: str) -> dict[str, typing.Any]:
        """
        Return the calibration configuration for a given configuration name,
        with optional post-processing to generate exposure times from a
        constrained random distribution if specified.
        This method extends the base implementation by checking if the
        configuration includes the `constrained_random_exposure_times` block.
        If present, it uses the provided `bin_edges` and `samples_per_bin` to
        generate a list of uniformly distributed random exposure times, and
        overwrites the `exposure_times` field with the generated values.
        Parameters
        ----------
        name : str
            Name of the calibration configuration to retrieve.
        Returns
        -------
        dict[str, Any]
            The full calibration configuration dictionary, with
            `exposure_times` updated if `constrained_random_exposure_times`
            was specified.
        """

        config = super().get_calibration_configuration(name)

        random_exptimes = config.get("constrained_random_exposure_times")
        if random_exptimes is not None:
            if random_exptimes["random_seed"] is None:
                t = time.localtime()
                datetime_int = int(time.strftime("%y%m%d%H%M", t))
                config["constrained_random_exposure_times"][
                    "random_seed"
                ] = datetime_int
            exptimes, levels = self.generate_random_exposure_times(
                random_exptimes["samples_per_bin"],
                random_exptimes["bin_edges"],
                random_exptimes["bin_dac_values"],
                random_exptimes[
                    "random_seed"
                ],  # is this picking up that change? Not confident of that
            )
            config["exposure_times"] = exptimes
            config["ptc_dac_values"] = levels

        return config

    async def calculate_optimized_exposure_times(
        self, wavelengths: list, config_data: dict
    ) -> list[MTCalsysExposure]:
        """Calculates the exposure times for the electrometer and
        fiber spectrograph given the type and wavelength of the exposure
        and the length of the camera exposure time

        Parameters
        ----------
        wavelengths : `list`
            List of all wavelengths for this exposure list
        config_data : `dict`
            Dictionary of config data

        Returns
        -------
        exposure_list : `list`[ATCalsysExposure|MTCalsysExposure]
            List of exposure information, includes wavelength
            and camera, fiberspectrograph and electrometer exposure times,
            and LED dac value.
        """
        exposures: list[MTCalsysExposure] = []

        exptimes = config_data["exposure_times"]
        if config_data.get("ptc_dac_values") is not None:
            levels = config_data["ptc_dac_values"]
            if config_data.get("exp_list_start_idx") is not None:
                exptimes = exptimes[config_data.get("exp_list_start_idx") :]
        else:
            levels = [config_data["dac_value"]] * len(exptimes)

        for wavelength in wavelengths:

            for i, exptime in enumerate(exptimes):
                dac = levels[i]

                electrometer_exptime = (
                    await self._calculate_electrometer_exposure_times(
                        exptimes=config_data["exposure_times"],
                        electrometer_integration_time=config_data[
                            "electrometer_integration_time"
                        ],
                        use_electrometer=self.use_electrometer,
                    )
                )

                fiberspectrograph_exptime_red = (
                    await self._calculate_fiberspectrograph_exposure_times(
                        exptimes=config_data["exposure_times"],
                        use_fiberspectrograph=self.use_fiberspectrograph_red,
                        color="red",
                    )
                )

                fiberspectrograph_exptime_blue = (
                    await self._calculate_fiberspectrograph_exposure_times(
                        exptimes=config_data["exposure_times"],
                        use_fiberspectrograph=self.use_fiberspectrograph_blue,
                        color="blue",
                    )
                )

                for n in range(config_data["n_flat"]):
                    exposures.append(
                        MTCalsysExposure(
                            wavelength=wavelength,
                            camera=exptime,
                            dacValue=dac,
                            electrometer=electrometer_exptime[0],
                            fiberspectrograph_red=fiberspectrograph_exptime_red[0],
                            fiberspectrograph_blue=fiberspectrograph_exptime_blue[0],
                        )
                    )

        return exposures

    async def _calculate_electrometer_exposure_times(
        self,
        exptimes: list,
        electrometer_integration_time: float,
        use_electrometer: bool,
    ) -> list[float | None]:
        """Calculates the optimal exposure time for the electrometer

        Parameters
        ----------
        exptime : `list`
            List of Camera exposure times
        use_electrometer : `bool`
            Identifies if the electrometer will be used in the exposure

        Returns
        -------
        `list`[`float` | `None`]
            Exposure times for the electrometer
        """
        # TODO (DM-44777): Update optimized exposure times
        electrometer_buffer_size = 16667
        electrometer_integration_overhead = 0.00254
        electrometer_time_separation_vs_integration = 3.07

        electrometer_exptimes: list[float | None] = []
        for exptime in exptimes:
            if use_electrometer:
                time_sep = (
                    electrometer_integration_time
                    * electrometer_time_separation_vs_integration
                ) + electrometer_integration_overhead
                max_exp_time = electrometer_buffer_size * time_sep
                if exptime > max_exp_time:
                    electrometer_exptimes.append(max_exp_time)
                    self.log.info(
                        f"Electrometer exposure time reduced to {max_exp_time}"
                    )
                else:
                    electrometer_exptimes.append(exptime)
            else:
                electrometer_exptimes.append(None)
        return electrometer_exptimes

    async def _calculate_fiberspectrograph_exposure_times(
        self,
        exptimes: list,
        use_fiberspectrograph: bool,
        color: str,
    ) -> list[float | None]:
        """Calculates the optimal exposure time for the fiberspectrograph

        Parameters
        ----------
        exptimes : `list`
            List of Camera exposure times
        use_fiberspectrograph : `bool`
            Identifies if the fiberspectrograph will be used in the exposure
        color: `str`
            Color of fiber spectrograph

        Returns
        -------
        `list`[`float` | `None`]
            Exposure times for the fiberspectrograph
        """
        # TODO (DM-44777): Update optimized exposure times. Currently the
        # result only depends on use_fiberspectrograph/color, not on the
        # values in exptimes (only its length is used), which is why
        # take_fiber_spectrograph_dark can call this with a placeholder
        # exptimes list. If this is updated to derive exposure times from
        # the camera exptimes, take_fiber_spectrograph_dark will need its
        # own dark-specific calculation instead.
        fiberspectrograph_exptimes: list[float | None] = []
        base_exptimes = {"blue": 30, "red": 20}
        for exptime in exptimes:
            if use_fiberspectrograph:
                base_exptime = base_exptimes[color]
                fiberspectrograph_exptimes.append(base_exptime)
            else:
                fiberspectrograph_exptimes.append(None)
        return fiberspectrograph_exptimes

    async def _take_data(
        self,
        mtcamera_exptime: float,
        mtcamera_filter: str,
        exposure_metadata: dict,
        fiber_spectrum_red_exposure_time: float | None,
        fiber_spectrum_blue_exposure_time: float | None,
        electrometer_exposure_time: float | None,
        delay_before: float = 1,
        delay_after: float = 1,
        calibration_type: CalibrationType = CalibrationType.WhiteLight,
        nburst: int = 5,
        laser_mode: int = 1,
        sequence_name: str | None = None,
        wavelength: int | None = None,
        wait_time: int = 10,
        cbp_cal: bool = False,
    ) -> dict:

        if self.mtcamera is not None:
            avail_filters = await self.mtcamera.get_available_filters()
            avail_filters = avail_filters[0].split(",")

            standard_filters = {"u_24", "g_6", "r_57", "i_39", "z_20", "y_10", "NONE"}
            avail_filters = [f for f in avail_filters if f in standard_filters]
            if mtcamera_filter in avail_filters:
                mtcamera_exposure_task = self.mtcamera.take_flats(
                    mtcamera_exptime,
                    nflats=1,
                    filter=mtcamera_filter,
                    **exposure_metadata,
                )
            else:
                self.log.info(
                    f"Filter {mtcamera_filter} not installed. Skipping sequence {sequence_name}"
                )
        else:
            self.log.debug("Taking Data without MTCamera")

        exposures_done: asyncio.Future = asyncio.Future()

        group_id = exposure_metadata.get("group_id", "")

        if group_id == "":
            self.log.warning(
                "No Group ID for Electrometer/Fiber Spectrograph exposures. Continuing."
            )

        electrometer_exposure_coroutine = self.take_electrometer_scan(
            exposure_time=electrometer_exposure_time,
            exposures_done=exposures_done,
            group_id=group_id,
            calibration_type=calibration_type,
            sequence_name=sequence_name,
        )

        if cbp_cal:
            cbpcal_electrometer_exposure_coroutine = self.take_electrometer_scan(
                exposure_time=electrometer_exposure_time,
                exposures_done=exposures_done,
                group_id=group_id,
                calibration_type=calibration_type,
                sequence_name=sequence_name,
                cbp_cal=True,
            )

        if calibration_type == CalibrationType.CBP:
            if laser_mode == 4:
                laser_burst_coroutine = self.take_bursts(
                    nburst=nburst,
                    delay_before=delay_before,
                    delay_after=delay_after,
                    wait_time=wait_time,
                )
                try:
                    electrometer_exposure_task = asyncio.create_task(
                        electrometer_exposure_coroutine
                    )
                    if cbp_cal:
                        cbpcal_exposure_task = asyncio.create_task(
                            cbpcal_electrometer_exposure_coroutine
                        )
                    laser_burst_task = asyncio.create_task(laser_burst_coroutine)
                    if self.mtcamera is not None:
                        mtcamera_exposure_id = await mtcamera_exposure_task
                    else:
                        mtcamera_exposure_id = [0]
                finally:
                    exposures_done.set_result(True)
                    if cbp_cal:
                        (
                            electrometer_exposure_result,
                            cbpcal_exposure_result,
                            laser_burst_result,
                        ) = await asyncio.gather(
                            electrometer_exposure_task,
                            cbpcal_exposure_task,
                            laser_burst_task,
                        )
                    else:
                        electrometer_exposure_result, laser_burst_result = (
                            await asyncio.gather(
                                electrometer_exposure_task,
                                laser_burst_task,
                            )
                        )
                if cbp_cal:
                    return {
                        mtcamera_exposure_id[0]: dict(
                            cbp_electrometer_exposure_result=electrometer_exposure_result,
                            cbpcal_electrometer_exposure_result=cbpcal_exposure_result,
                        )
                    }
                else:
                    return {
                        mtcamera_exposure_id[0]: dict(
                            electrometer_exposure_result=electrometer_exposure_result,
                        )
                    }
            else:
                try:
                    electrometer_exposure_task = asyncio.create_task(
                        electrometer_exposure_coroutine
                    )
                    if self.mtcamera is not None:
                        mtcamera_exposure_id = await mtcamera_exposure_task
                    else:
                        mtcamera_exposure_id = [0]
                finally:
                    exposures_done.set_result(True)
                    (electrometer_exposure_result,) = await asyncio.gather(
                        electrometer_exposure_task,
                    )

                return {
                    mtcamera_exposure_id[0]: dict(
                        electrometer_exposure_result=electrometer_exposure_result,
                    )
                }

        else:

            fiber_spectrum_red_exposure_coroutine = self.take_fiber_spectrum(
                fiberspectrograph_color="red",
                exposure_time=fiber_spectrum_red_exposure_time,
                exposures_done=exposures_done,
                group_id=group_id,
            )

            fiber_spectrum_blue_exposure_coroutine = self.take_fiber_spectrum(
                fiberspectrograph_color="blue",
                exposure_time=fiber_spectrum_blue_exposure_time,
                exposures_done=exposures_done,
                group_id=group_id,
            )

            try:
                fiber_spectrum_red_exposure_task = asyncio.create_task(
                    fiber_spectrum_red_exposure_coroutine
                )
                fiber_spectrum_blue_exposure_task = asyncio.create_task(
                    fiber_spectrum_blue_exposure_coroutine
                )
                electrometer_exposure_task = asyncio.create_task(
                    electrometer_exposure_coroutine
                )
                if self.mtcamera is not None:
                    mtcamera_exposure_id = await mtcamera_exposure_task
                else:
                    mtcamera_exposure_id = [0]
            finally:
                exposures_done.set_result(True)
                (
                    fiber_spectrum_red_exposure_result,
                    fiber_spectrum_blue_exposure_result,
                    electrometer_exposure_result,
                ) = await asyncio.gather(
                    fiber_spectrum_red_exposure_task,
                    fiber_spectrum_blue_exposure_task,
                    electrometer_exposure_task,
                )

            return {
                mtcamera_exposure_id[0]: dict(
                    fiber_spectrum_red_exposure_result=fiber_spectrum_red_exposure_result,
                    fiber_spectrum_blue_exposure_result=fiber_spectrum_blue_exposure_result,
                    electrometer_exposure_result=electrometer_exposure_result,
                )
            }

    async def _resolve_electrometers(self, sequence_name: str | None) -> list:
        if self.electrometer_names is None:
            names = []

            if sequence_name is not None:
                config_data = self.get_calibration_configuration(sequence_name)
                for name, index in self.electrometers.items():
                    if config_data[f"use_{name}_electrometer"]:
                        names.append(f"electrometer_{index}")
            else:
                names.append(f"electrometer_{self.electrometer_projector_index}")

            self.electrometer_names = names

        return [getattr(self.rem, name) for name in self.electrometer_names]

    async def take_electrometer_scan(
        self,
        exposure_time: float | None,
        sequence_name: str | None,
        group_id: str,
        exposures_done: asyncio.Future,
        calibration_type: CalibrationType = CalibrationType.WhiteLight,
        cbp_cal: bool = False,
    ) -> list[str]:
        """Perform an electrometer scan for the specified duration.

        Parameters
        ----------
        exposure_time : `float`
            Exposure time for the fiber spectrum (seconds).
        exposures_done : `asyncio.Future`
            A future indicating when the camera exposures where complete.
        cbp_cal : `bool`
            Whether the electrometer for this scan is the cbp cal electrometer.

        Returns
        -------
        electrometer_exposures : `list`[`str`]
            List of large file urls.
        """

        electrometer_exposures: list[str] = []

        electrometers = await self._resolve_electrometers(sequence_name)

        if exposure_time is not None:

            # Flush all first
            for electrometer in electrometers:
                electrometer.evt_largeFileObjectAvailable.flush()

            # Start all scans
            scan_tasks = [
                electrometer.cmd_startScanDt.set_start(
                    scanDuration=exposure_time,
                    groupId=group_id,
                    timeout=exposure_time + self.long_timeout,
                )
                for electrometer in electrometers
            ]

            scan_results = await asyncio.gather(*scan_tasks, return_exceptions=True)

            for result in scan_results:
                if isinstance(result, salobj.AckTimeoutError):
                    self.log.exception("Timed out waiting for command ack.")

            # Wait for all LFOs
            lfo_tasks = [
                electrometer.evt_largeFileObjectAvailable.next(
                    timeout=self.long_timeout, flush=False
                )
                for electrometer in electrometers
            ]

            try:
                results = await asyncio.gather(*lfo_tasks, return_exceptions=True)

                for result in results:
                    if isinstance(result, Exception):
                        self.log.warning("Electrometer LFO timeout.")
                    assert not isinstance(result, BaseException)
                    electrometer_exposures.append(result.url)

            except asyncio.TimeoutError:
                # TODO (DM-44634): Remove this work around to electrometer
                # going to FAULT when issue is resolved.
                self.log.warning(
                    "Time out waiting for electrometer data. Making sure electrometer "
                    "is in enabled state and continuing."
                )
                await salobj.set_summary_state(electrometer, salobj.State.STANDBY)
                await salobj.set_summary_state(electrometer, salobj.State.ENABLED)
                if sequence_name is not None:
                    config_data = self.get_calibration_configuration(sequence_name)

                    if self.use_electrometer:
                        await self.setup_electrometers(
                            mode=str(config_data["electrometer_mode"]),
                            range=float(config_data["electrometer_range"]),
                            integration_time=float(
                                config_data["electrometer_integration_time"]
                            ),
                            electrometer_names=self.electrometer_names,
                        )

        return electrometer_exposures

    async def take_fiber_spectrograph_dark(
        self,
        group_id: str,
    ) -> dict[str, list[str]]:
        """Take dark exposures with the enabled fiber spectrographs.

        Stops the TunableLaser if it is Enabled and propagating before
        taking the dark exposures and restarts it afterwards. Also turns
        off all LEDs. The laser restart is guaranteed via a ``finally``
        block.

        The TunableLaser's ``detailedState`` event can be left reporting
        ``PROPAGATING_*`` even after the CSC has been put in STANDBY, since
        the detailed state is not required to be updated when the laser is
        not Enabled. To avoid acting on that stale state, this method first
        checks whether the TunableLaser is Enabled; if it is not, it is
        treated as not propagating and no stop/restart commands are sent
        to it.

        If the TunableLaser or LED projector reject the stop/restart or
        LED shutdown commands because they are not Enabled, the rejection
        is logged and ignored instead of raising an error.

        Exposure times are determined by
        `_calculate_fiberspectrograph_exposure_times`.

        Parameters
        ----------
        group_id : `str`
            Group ID for the exposures.

        Returns
        -------
        dark_exposures : `dict` [`str`, `list` [`str`]]
            Dictionary with keys ``"red"`` and ``"blue"`` containing
            lists of large file object URLs from the dark exposures.
        """
        laser_enabled = (
            await self.get_state("tunablelaser", ignore_timeout=True)
        ) == salobj.State.ENABLED

        laser_was_propagating = False
        if laser_enabled:
            laser_state = await self.rem.tunablelaser.evt_detailedState.aget(
                timeout=self.long_timeout
            )
            laser_was_propagating = laser_state.detailedState in {
                LaserDetailedState.PROPAGATING_CONTINUOUS_MODE,
                LaserDetailedState.PROPAGATING_BURST_MODE,
            }
        else:
            self.log.info(
                "TunableLaser is not Enabled; skipping laser propagation "
                "check for fiber spectrograph dark."
            )

        if laser_was_propagating:
            self.log.info("Stopping laser propagation for fiber spectrograph dark.")
            try:
                await self.laser_stop_propagate()
            except salobj.AckError as e:
                if e.ackcmd.ack != salobj.SalRetCode.CMD_NOPERM:
                    raise
                self.log.warning(
                    "TunableLaser rejected stopPropagateLaser, likely because "
                    f"it is not Enabled; continuing without stopping it: {e}"
                )
                laser_was_propagating = False

        exposures_done: asyncio.Future = asyncio.Future()
        exposures_done.set_result(True)

        try:
            # Turn off all LEDs. Done inside the try so a failure here still
            # restarts the laser in the finally block below.
            try:
                await self.rem.ledprojector.cmd_switchAllOff.start(
                    timeout=self.long_timeout
                )
            except salobj.AckError as e:
                if e.ackcmd.ack != salobj.SalRetCode.CMD_NOPERM:
                    raise
                self.log.warning(
                    "LED projector rejected switchAllOn, likely because it is "
                    f"not Enabled; continuing without turning off the LEDs: {e}"
                )

            # exptimes=[None] is a placeholder: the exposure time values
            # currently have no effect on the result (see TODO in
            # _calculate_fiberspectrograph_exposure_times), only the list
            # length does, so a single-element list is enough to get one
            # dark exposure time per color.
            red_exposure_time = (
                await self._calculate_fiberspectrograph_exposure_times(
                    exptimes=[None],
                    use_fiberspectrograph=self.use_fiberspectrograph_red,
                    color="red",
                )
            )[0]
            blue_exposure_time = (
                await self._calculate_fiberspectrograph_exposure_times(
                    exptimes=[None],
                    use_fiberspectrograph=self.use_fiberspectrograph_blue,
                    color="blue",
                )
            )[0]

            red_task = asyncio.create_task(
                self.take_fiber_spectrum(
                    fiberspectrograph_color="red",
                    exposure_time=red_exposure_time,
                    group_id=group_id,
                    exposures_done=exposures_done,
                )
            )
            blue_task = asyncio.create_task(
                self.take_fiber_spectrum(
                    fiberspectrograph_color="blue",
                    exposure_time=blue_exposure_time,
                    group_id=group_id,
                    exposures_done=exposures_done,
                )
            )
            red_result, blue_result = await asyncio.gather(red_task, blue_task)
        finally:
            if laser_was_propagating:
                self.log.info(
                    "Restarting laser propagation after fiber spectrograph dark."
                )
                try:
                    await self.laser_start_propagate()
                except salobj.AckError as e:
                    if e.ackcmd.ack != salobj.SalRetCode.CMD_NOPERM:
                        raise
                    self.log.warning(
                        "TunableLaser rejected startPropagateLaser, likely "
                        f"because it is not Enabled; leaving it as is: {e}"
                    )

        return {"red": red_result, "blue": blue_result}

    async def take_fiber_spectrum(
        self,
        fiberspectrograph_color: str,
        exposure_time: float | None,
        group_id: str,
        exposures_done: asyncio.Future,
    ) -> list[str]:
        """Take exposures with the fiber spectrograph until
        the exposures with the camera are complete.

        This method will continue to take data with the fiber
        spectrograph until the exposures_done future is done.

        Parameters
        ----------
        exposure_time : `float`
            Exposure time for the fiber spectrum (seconds).
        exposures_done : `asyncio.Future`
            A future indicating when the camera exposures where complete.

        Returns
        -------
        fiber_spectrum_exposures : `list`[`str`]
            List of large file urls.
        """
        fiber_spectrum_exposures = []

        if exposure_time is not None:
            if fiberspectrograph_color == "blue":
                fiberspec = self.fiberspectrograph_blue
            elif fiberspectrograph_color == "red":
                fiberspec = self.fiberspectrograph_red
            fiberspec.evt_largeFileObjectAvailable.flush()

            try:
                await fiberspec.cmd_expose.set_start(
                    duration=exposure_time,
                    numExposures=1,
                    groupId=group_id,
                    timeout=exposure_time + self.long_long_timeout,
                )

            except salobj.AckTimeoutError:
                self.log.exception("Timed out waiting for the command ack. Continuing.")

            lfo = await fiberspec.evt_largeFileObjectAvailable.next(
                timeout=self.long_long_timeout, flush=False
            )

            fiber_spectrum_exposures.append(lfo.url)

        return fiber_spectrum_exposures

    @property
    def electrometer_flatfield(self) -> salobj.Remote:
        return getattr(self.rem, f"electrometer_{self.electrometer_projector_index}")

    @property
    def electrometer_cbp(self) -> salobj.Remote:
        return getattr(self.rem, f"electrometer_{self.electrometer_cbp_index}")

    @property
    def electrometer_cbpcal(self) -> salobj.Remote:
        return getattr(self.rem, f"electrometer_{self.electrometer_cbpcal_index}")

    @property
    def fiberspectrograph_red(self) -> salobj.Remote:
        return getattr(
            self.rem, f"fiberspectrograph_{self.fiberspectrograph_red_index}"
        )

    @property
    def fiberspectrograph_blue(self) -> salobj.Remote:
        return getattr(
            self.rem, f"fiberspectrograph_{self.fiberspectrograph_blue_index}"
        )

    @property
    def linearstage_led_focus(self) -> salobj.Remote:
        """Horizontal linear stage that moves the mirror, extending
        the distance between the 3rd and 4th lenses.
        """
        return getattr(self.rem, f"linearstage_{self.linearstage_led_focus_index}")

    @property
    def linearstage_laser_focus(self) -> salobj.Remote:
        """Horizontal linear stage that moves a lens to focus the
        laser light from the fiber
        """
        return getattr(self.rem, f"linearstage_{self.linearstage_laser_focus_index}")

    @property
    def linearstage_led_select(self) -> salobj.Remote:
        """Horizontal linear stage that moves between LED modules"""
        return getattr(self.rem, f"linearstage_{self.linearstage_led_select_index}")

    @property
    def linearstage_projector_select(self) -> salobj.Remote:
        """Vertical linear stage that selects between the LED
        or laser projectors
        """
        return getattr(self.rem, f"linearstage_{self.linearstage_select_index}")
