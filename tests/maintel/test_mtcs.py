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
import copy
import logging
import time
import types
import typing
import unittest.mock

import astropy.units as units
import numpy as np
import pytest
from astropy.coordinates import Angle
from lsst.ts import salobj, utils, xml
from lsst.ts.observatory.control.mock.mtcs_async_mock import MTCSAsyncMock
from lsst.ts.observatory.control.utils import RotType
from lsst.ts.xml.enums import MTM1M3, MTM2, MTDome, MTMount, MTRotator


class TestMTCS(MTCSAsyncMock):
    async def setUp(self) -> None:
        """Reset mocks before each test."""
        await super().setUp()
        self.mtcs.get_m1m3_bump_test_status = unittest.mock.AsyncMock()
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.next = (
            unittest.mock.AsyncMock()
        )

    async def test_coord_facility(self) -> None:
        az = 0.0
        el = 75.0

        radec = self.mtcs.radec_from_azel(az=az, el=el)

        azel = self.mtcs.azel_from_radec(ra=radec.ra, dec=radec.dec)

        pa = self.mtcs.parallactic_angle(ra=radec.ra, dec=radec.dec)

        assert utils.angle_diff(az, azel.az.value).value == pytest.approx(0.0, abs=0.5)
        assert el == pytest.approx(azel.alt.value, abs=0.5)
        assert pa.value == pytest.approx(3.12, abs=0.5)

        # Test passing a time that is 60s in the future
        obs_time = utils.astropy_time_from_tai_unix(utils.current_tai() + 60.0)

        radec = self.mtcs.radec_from_azel(az=az, el=el, time=obs_time)

        azel = self.mtcs.azel_from_radec(ra=radec.ra, dec=radec.dec, time=obs_time)

        pa = self.mtcs.parallactic_angle(ra=radec.ra, dec=radec.dec, time=obs_time)

        utils.assert_angles_almost_equal(az, azel.az, max_diff=5e-5)
        assert el == pytest.approx(azel.alt.value, abs=5e-6)
        assert pa.value == pytest.approx(3.1269, abs=5e-2)

    async def test_set_azel_slew_checks(self) -> None:
        original_check = copy.copy(self.mtcs.check)

        check = self.mtcs.set_azel_slew_checks(True)

        for comp in self.mtcs.components_attr:
            assert getattr(self.mtcs.check, comp) == getattr(original_check, comp)

        for comp in {"mtdome", "mtdometrajectory"}:
            assert getattr(check, comp)

        check = self.mtcs.set_azel_slew_checks(False)

        for comp in {"mtdome", "mtdometrajectory"}:
            assert not getattr(check, comp)

    async def test_wait_for_dome_azel_inposition_ignores_shutter(self) -> None:
        not_aligned = unittest.mock.Mock(
            vignetted=xml.enums.MTDomeTrajectory.TelescopeVignetted.FULLY,
            azimuth=xml.enums.MTDomeTrajectory.TelescopeVignetted.PARTIALLY,
            elevation=xml.enums.MTDomeTrajectory.TelescopeVignetted.NO,
            shutter=xml.enums.MTDomeTrajectory.TelescopeVignetted.FULLY,
        )
        aligned = unittest.mock.Mock(
            vignetted=xml.enums.MTDomeTrajectory.TelescopeVignetted.FULLY,
            azimuth=xml.enums.MTDomeTrajectory.TelescopeVignetted.NO,
            elevation=xml.enums.MTDomeTrajectory.TelescopeVignetted.NO,
            shutter=xml.enums.MTDomeTrajectory.TelescopeVignetted.FULLY,
        )
        telescope_vignetted = self.mtcs.rem.mtdometrajectory.evt_telescopeVignetted

        with unittest.mock.patch.object(
            telescope_vignetted,
            "flush",
            new=unittest.mock.Mock(),
        ) as flush_telescope_vignetted, unittest.mock.patch.object(
            telescope_vignetted,
            "aget",
            new=unittest.mock.AsyncMock(return_value=not_aligned),
        ), unittest.mock.patch.object(
            telescope_vignetted,
            "next",
            new=unittest.mock.AsyncMock(return_value=aligned),
        ) as next_telescope_vignetted:
            result = await self.mtcs.wait_for_dome_azel_inposition()

        flush_telescope_vignetted.assert_called_once_with()
        next_telescope_vignetted.assert_awaited_once_with(
            flush=False, timeout=self.mtcs.dome_azel_in_position_timeout
        )
        assert result == "MTDome azimuth and elevation in position."

    async def test_wait_for_dome_azel_inposition_accepts_unknown_elevation(
        self,
    ) -> None:
        azimuth_aligned = unittest.mock.Mock(
            azimuth=xml.enums.MTDomeTrajectory.TelescopeVignetted.NO,
            elevation=xml.enums.MTDomeTrajectory.TelescopeVignetted.UNKNOWN,
        )
        telescope_vignetted = self.mtcs.rem.mtdometrajectory.evt_telescopeVignetted

        with unittest.mock.patch.object(
            telescope_vignetted,
            "flush",
            new=unittest.mock.Mock(),
        ), unittest.mock.patch.object(
            telescope_vignetted,
            "aget",
            new=unittest.mock.AsyncMock(return_value=azimuth_aligned),
        ), unittest.mock.patch.object(
            telescope_vignetted,
            "next",
            new=unittest.mock.AsyncMock(),
        ) as next_telescope_vignetted:
            with self.assertLogs(self.mtcs.log, level=logging.INFO) as logs:
                result = await self.mtcs.wait_for_dome_azel_inposition()

        next_telescope_vignetted.assert_not_awaited()
        assert result == "MTDome azimuth and elevation in position."
        assert any(
            "elevation vignetting is UNKNOWN" in message for message in logs.output
        )

    async def test_wait_for_dome_azel_inposition_timeout(self) -> None:
        not_aligned = unittest.mock.Mock(
            azimuth=xml.enums.MTDomeTrajectory.TelescopeVignetted.PARTIALLY,
            elevation=xml.enums.MTDomeTrajectory.TelescopeVignetted.UNKNOWN,
        )
        telescope_vignetted = self.mtcs.rem.mtdometrajectory.evt_telescopeVignetted

        with unittest.mock.patch.object(
            telescope_vignetted,
            "flush",
            new=unittest.mock.Mock(),
        ), unittest.mock.patch.object(
            telescope_vignetted,
            "aget",
            new=unittest.mock.AsyncMock(return_value=not_aligned),
        ), unittest.mock.patch.object(
            telescope_vignetted,
            "next",
            new=unittest.mock.AsyncMock(side_effect=asyncio.TimeoutError()),
        ):
            with pytest.raises(
                RuntimeError,
                match="did not align with the telescope.*PARTIALLY",
            ):
                await self.mtcs.wait_for_dome_azel_inposition(timeout=1.0)

    async def test_slew_ephem_target(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        await self.mtcs.enable_dome_following()

        ephem_file = "test_ephem.json"
        target_name = "Chariklo"
        rot_sky = 0.0

        await self.mtcs.slew_ephem_target(
            ephem_file=ephem_file, target_name=target_name, rot_sky=rot_sky
        )

        self.mtcs.rem.mtptg.cmd_ephemTarget.set.assert_called_with(
            ephemFile=ephem_file,
            targetName=target_name,
            dRA=0.0,
            dDec=0.0,
            rotPA=Angle(rot_sky, unit=units.deg).deg,
            validateOnly=False,
            timeout=240.0,
        )

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

    async def test_slew_object(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"

        radec_icrs = self.mtcs.object_list_get(name)

        await self.mtcs.slew_object(name=name, rot_type=RotType.Sky)

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=radec_icrs.ra.hour,
            declination=radec_icrs.dec.deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=0.0,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_awaited()

    async def test_slew_icrs(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"

        await self.mtcs.slew_icrs(
            ra=ra, dec=dec, target_name=name, rot_type=RotType.Sky
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=0.0,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_called()

        self.assert_m1m3_booster_valve()
        self.assert_compensation_mode()

    async def test_slew_icrs_stop(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"

        await self.mtcs.slew_icrs(
            ra=ra,
            dec=dec,
            target_name=name,
            stop_before_slew=True,
            rot_type=RotType.Sky,
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=0.0,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called()

        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_awaited()

    async def test_slew_icrs_rot(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"
        rot = 45.0

        await self.mtcs.slew_icrs(
            ra=ra, dec=dec, rot=rot, rot_type=RotType.Sky, target_name=name
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=rot,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_awaited()

    async def test_slew_icrs_rot_physical(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"
        rot = 45.0

        await self.mtcs.slew_icrs(
            ra=ra, dec=dec, rot=rot, rot_type=RotType.Physical, target_name=name
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=rot,
            rotStartFrame=self.mtcs.RotFrame.FIXED,
            rotTrackFrame=self.mtcs.RotFrame.FIXED,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_called()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_awaited()

    async def test_slew_icrs_rot_physical_sky(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"
        rot = 45.0

        await self.mtcs.slew_icrs(
            ra=ra, dec=dec, rot=rot, rot_type=RotType.PhysicalSky, target_name=name
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=rot,
            rotStartFrame=self.mtcs.RotFrame.FIXED,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_called()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_awaited()

    async def test_slew_icrs_with_offset(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"
        offset_x = 10.0
        offset_y = -10.0

        await self.mtcs.slew_icrs(
            ra=ra,
            dec=dec,
            rot_type=RotType.Sky,
            offset_x=offset_x,
            offset_y=offset_y,
            target_name=name,
        )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=0.0,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_called_with(
            dx=offset_x * self.mtcs.plate_scale,
            dy=offset_y * self.mtcs.plate_scale,
            num=0,
        )

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_called()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called_once()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called_once()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called_once()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_called_with(
            timeout=self.mtcs.fast_timeout
        )

    async def test_slew_icrs_ccw_following_off(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        name = "HD 185975"
        ra = "20:28:18.74"
        dec = "-87:28:19.9"

        self._mtmount_evt_cameraCableWrapFollowing.enabled = 0

        with self.assertRaisesRegex(RuntimeError, r"CCW Following Disabled"):
            await self.mtcs.slew_icrs(
                ra=ra, dec=dec, target_name=name, rot_type=RotType.Sky
            )

        self.mtcs.rem.mtptg.cmd_raDecTarget.set.assert_called_with(
            ra=Angle(ra, unit=units.hourangle).hour,
            declination=Angle(dec, unit=units.deg).deg,
            targetName=name,
            frame=self.mtcs.CoordFrame.ICRS,
            rotAngle=0.0,
            rotStartFrame=self.mtcs.RotFrame.TARGET,
            rotTrackFrame=self.mtcs.RotFrame.TARGET,
            azWrapStrategy=self.mtcs.WrapStrategy.MAXTIMEONTARGET,
            timeOnTarget=0.0,
            epoch=2000,
            equinox=2000,
            parallax=0,
            pmRA=0,
            pmDec=0,
            rv=0,
            dRA=0.0,
            dDec=0.0,
            rotMode=self.mtcs.RotMode.FIELD,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_not_called()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_not_called()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_not_called()

        self.mtcs.rem.mtptg.cmd_raDecTarget.start.assert_not_called()
        self.mtcs.rem.mtptg.cmd_poriginOffset.start.assert_not_called()

    async def test_point_azel(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        az = 180.0
        el = 45.0
        rot_tel = 45
        target_name = "test_position"

        await self.mtcs.point_azel(
            az=az, el=el, rot_tel=rot_tel, target_name=target_name
        )

        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_called_with(
            targetName=target_name,
            azDegs=az,
            elDegs=el,
            rotPA=rot_tel,
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set.assert_not_called()

        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_not_awaited()

        self.mtcs.rem.mtmount.evt_elevationInPosition.flush.assert_called()
        self.mtcs.rem.mtmount.evt_azimuthInPosition.flush.assert_called()
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called()

    async def test_track_target(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        await self.mtcs.start_tracking()

        self.mtcs.rem.mtptg.cmd_startTracking.start.assert_awaited()

    async def test_enable_ccw_following(self) -> None:
        await self.mtcs.enable_ccw_following()

        self.mtcs.rem.mtmount.cmd_enableCameraCableWrapFollowing.start.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        assert self._mtmount_evt_cameraCableWrapFollowing.enabled == 1

    async def test_disable_ccw_following(self) -> None:
        await self.mtcs.disable_ccw_following()

        self.mtcs.rem.mtmount.cmd_disableCameraCableWrapFollowing.start.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        assert self._mtmount_evt_cameraCableWrapFollowing.enabled == 0

    async def test_offset_radec(self) -> None:
        # Test offset_radec
        ra_offset, dec_offset = 10.0, -10.0
        await self.mtcs.offset_radec(ra=ra_offset, dec=dec_offset)

        self.mtcs.rem.mtptg.cmd_offsetRADec.set_start.assert_called_with(
            type=1, off1=ra_offset, off2=dec_offset, num=0
        )

        self.assert_m1m3_booster_valve()

    async def test_offset_radec_with_absorb(self) -> None:
        # Test offset_radec with absorb=True
        ra_offset, dec_offset = 10.0, -10.0
        await self.mtcs.offset_radec(ra=ra_offset, dec=dec_offset, absorb=True)

        self.mtcs.rem.mtptg.cmd_offsetRADec.set_start.assert_called_with(
            type=1, off1=ra_offset, off2=dec_offset, num=0
        )

        self.mtcs.rem.mtptg.cmd_offsetAbsorb.set_start.assert_called_with(
            num=0, timeout=self.mtcs.fast_timeout
        )

        self.assert_m1m3_booster_valve()

    async def test_offset_azel(self) -> None:
        az_offset, el_offset = 10.0, -10.0

        # Default call should yield relative=True, absorb=False
        await self.mtcs.offset_azel(az=az_offset, el=el_offset)

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az_offset, el=el_offset, num=1
        )
        self.assert_m1m3_booster_valve()

    async def test_offset_azel_with_defaults(self) -> None:
        az_offset, el_offset = 10.0, -10.0

        # Same as default but now pass the parameters
        await self.mtcs.offset_azel(
            az=az_offset, el=el_offset, relative=True, absorb=False
        )

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az_offset, el=el_offset, num=1
        )

    async def test_offset_azel_not_relative(self) -> None:
        az_offset, el_offset = 10.0, -10.0

        # Call with relative=False
        await self.mtcs.offset_azel(
            az=az_offset, el=el_offset, relative=False, absorb=False
        )

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az_offset, el=el_offset, num=0
        )

    async def test_offset_azel_relative_absorb(self) -> None:
        az_offset, el_offset = 10.0, -10.0

        # Call with relative=True and absorb=True
        await self.mtcs.offset_azel(
            az=az_offset, el=el_offset, relative=True, absorb=True
        )

        bore_sight_angle = self._mtrotator_tel_rotation.actualPosition + 90

        x, y, _ = np.matmul(
            [el_offset, az_offset, 0.0],
            self.mtcs.rotation_matrix(bore_sight_angle),
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set_start.assert_called_with(
            dx=x * self.mtcs.plate_scale, dy=y * self.mtcs.plate_scale, num=1
        )

    async def test_offset_azel_absorb(self) -> None:
        az_offset, el_offset = 10.0, -10.0

        # Call with relative=False and absorb=True
        await self.mtcs.offset_azel(
            az=az_offset, el=el_offset, relative=False, absorb=True
        )

        bore_sight_angle = self._mtrotator_tel_rotation.actualPosition + 90

        x, y, _ = np.matmul(
            [el_offset, az_offset, 0.0],
            self.mtcs.rotation_matrix(bore_sight_angle),
        )

        self.mtcs.rem.mtptg.cmd_poriginOffset.set_start.assert_called_with(
            dx=x * self.mtcs.plate_scale, dy=y * self.mtcs.plate_scale, num=0
        )

    async def test_reset_offsets(self) -> None:
        await self.mtcs.reset_offsets()

        self.mtcs.rem.mtptg.cmd_poriginClear.set_start.assert_any_call(
            num=0, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_poriginClear.set_start.assert_any_call(
            num=1, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_offsetClear.set_start.assert_any_call(
            num=0, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_offsetClear.set_start.assert_any_call(
            num=1, timeout=self.mtcs.fast_timeout
        )

    async def test_reset_offsets_absorbed(self) -> None:
        await self.mtcs.reset_offsets(absorbed=True, non_absorbed=False)

        self.mtcs.rem.mtptg.cmd_poriginClear.set_start.assert_any_call(
            num=0, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_poriginClear.set_start.assert_any_call(
            num=1, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_offsetClear.set_start.assert_not_called()

    async def test_reset_offsets_non_absorbed(self) -> None:
        await self.mtcs.reset_offsets(absorbed=False, non_absorbed=True)

        self.mtcs.rem.mtptg.cmd_poriginClear.set_start.assert_not_called()

        self.mtcs.rem.mtptg.cmd_offsetClear.set_start.assert_any_call(
            num=0, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtptg.cmd_offsetClear.set_start.assert_any_call(
            num=1, timeout=self.mtcs.fast_timeout
        )

    async def test_offset_xy(self) -> None:
        x_offset, y_offset = 10.0, -10.0

        # Default call should yield relative=True, absorb=False
        await self.mtcs.offset_xy(x=x_offset, y=y_offset)

        bore_sight_angle = self._mtrotator_tel_rotation.actualPosition + 90

        el, az, _ = np.matmul(
            [x_offset, y_offset, 0.0],
            self.mtcs.rotation_matrix(bore_sight_angle),
        )

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az, el=el, num=1
        )

        self.assert_m1m3_booster_valve()

    async def test_offset_xy_with_defaults(self) -> None:
        x_offset, y_offset = 10.0, -10.0

        # Same as default but now pass the parameters
        await self.mtcs.offset_xy(x=x_offset, y=y_offset, relative=True, absorb=False)

        bore_sight_angle = self._mtrotator_tel_rotation.actualPosition + 90

        el, az, _ = np.matmul(
            [x_offset, y_offset, 0.0],
            self.mtcs.rotation_matrix(bore_sight_angle),
        )

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az, el=el, num=1
        )

    async def test_offset_xy_not_relative(self) -> None:
        x_offset, y_offset = 10.0, -10.0

        # Call with relative=False
        await self.mtcs.offset_xy(x=x_offset, y=y_offset, relative=False, absorb=False)

        bore_sight_angle = self._mtrotator_tel_rotation.actualPosition + 90

        el, az, _ = np.matmul(
            [x_offset, y_offset, 0.0],
            self.mtcs.rotation_matrix(bore_sight_angle),
        )

        self.mtcs.rem.mtptg.cmd_offsetAzEl.set_start.assert_called_with(
            az=az, el=el, num=0
        )

    async def test_offset_xy_relative_absorb(self) -> None:
        x_offset, y_offset = 10.0, -10.0

        # Call with relative=True and absorb=True
        await self.mtcs.offset_xy(x=x_offset, y=y_offset, relative=True, absorb=True)

        self.mtcs.rem.mtptg.cmd_poriginOffset.set_start.assert_called_with(
            dx=x_offset * self.mtcs.plate_scale,
            dy=y_offset * self.mtcs.plate_scale,
            num=1,
        )

    async def test_offset_xy_absorb(self) -> None:
        x_offset, y_offset = 10.0, -10.0

        # Call with relative=False and absorb=True
        await self.mtcs.offset_xy(x=x_offset, y=y_offset, relative=False, absorb=True)

        self.mtcs.rem.mtptg.cmd_poriginOffset.set_start.assert_called_with(
            dx=x_offset * self.mtcs.plate_scale,
            dy=y_offset * self.mtcs.plate_scale,
            num=0,
        )

    async def test_park_dome(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        # Call the park_dome method
        await self.mtcs.park_dome()

        az_motion = await self.mtcs.rem.mtdome.evt_azMotion.aget(
            timeout=self.mtcs.park_dome_timeout
        )

        # Check the state of the azMotion event
        assert (
            az_motion.state == MTDome.MotionState.PARKED
        ), "Dome did not reach the PARKED state."
        assert az_motion.inPosition, "Dome is not in position."

    async def test_unpark_dome(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        # set initial PARKED state
        await self.mtcs.park_dome()

        await self.mtcs.unpark_dome()

        az_motion = await self.mtcs.rem.mtdome.evt_azMotion.aget()

        assert (
            az_motion.state != MTDome.MotionState.PARKED
        ), "Dome still in PARKED state."

    async def test_slew_dome_to(self) -> None:
        az = 90.0

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        check = self.get_all_checks()

        await self.mtcs.slew_dome_to(az=az, check=check)

        self.mtcs.rem.mtdome.evt_azMotion.flush.assert_called()

        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_awaited_with(
            enable=False, timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtdome.cmd_moveAz.set_start.assert_awaited_with(
            position=az, velocity=0.0, timeout=self.mtcs.long_long_timeout
        )

        assert self.mtcs.rem.mtdome.evt_azMotion.inPosition

    async def test_slew_dome_to_with_mtdometrajectory_ignored_and_following_enabled(
        self,
    ) -> None:
        az = 90.0
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        # Simulate mtdometrajectory ignored
        self.mtcs.check.mtdometrajectory = False

        # Patch check_dome_following to simulate dome following enabled
        async def always_true() -> bool:
            return True

        self.mtcs.check_dome_following = always_true

        with pytest.raises(RuntimeError) as excinfo:
            await self.mtcs.slew_dome_to(az=az)
        assert "is ignored" in str(
            excinfo.value
        ) and "dome following is enabled" in str(excinfo.value)

    async def test_close_dome_when_m1_cover_deployed_and_wrong_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.DEPLOYED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]

        await self.mtcs.close_dome()
        self.mtcs.rem.mtdome.cmd_closeShutter.start.assert_awaited()

    async def test_close_dome_when_m1_cover_retracted_and_ok_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el - 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.STOPPED_BRAKED,
        ]

        await self.mtcs.close_dome()
        self.mtcs.rem.mtdome.cmd_closeShutter.start.assert_awaited()

    async def test_close_dome_when_m1_cover_retracted_and_wrong_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]

        with pytest.raises(RuntimeError):
            await self.mtcs.close_dome()

    async def test_close_dome_when_forced(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]

        await self.mtcs.close_dome(force=True)
        self.mtcs.rem.mtdome.cmd_closeShutter.start.assert_awaited()

    async def test_close_dome_when_closed(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        await self.mtcs.close_dome()
        self.mtcs.rem.mtdome.cmd_closeShutter.start.assert_not_awaited()

    async def test_close_dome_wrong_state(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.ERROR,
            MTDome.MotionState.ERROR,
        ]
        with pytest.raises(RuntimeError):
            await self.mtcs.close_dome()

    async def test_close_dome_wrong_state_but_forced(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.ERROR,
            MTDome.MotionState.ERROR,
        ]

        await self.mtcs.close_dome(force=True)
        self.mtcs.rem.mtdome.cmd_closeShutter.start.assert_awaited()

    async def test_in_m1_cover_operational_range(self) -> None:
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el + 1.0
        )

        elevation_in_range = await self.mtcs.in_m1_cover_operational_range()

        assert elevation_in_range

    async def test_not_in_m1_cover_operational_range(self) -> None:
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el - 1.0
        )

        elevation_in_range = await self.mtcs.in_m1_cover_operational_range()

        assert not elevation_in_range

    async def test_park_mount_zenith(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        await self.mtcs.park_mount(MTMount.ParkPosition.ZENITH)

        self.mtcs.rem.mtmount.cmd_park.start.assert_awaited_with(
            position=MTMount.ParkPosition.ZENITH, timeout=self.mtcs.long_timeout
        )

    async def test_park_mount_horizon(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        await self.mtcs.park_mount(MTMount.ParkPosition.HORIZON)

        self.mtcs.rem.mtmount.cmd_park.start.assert_awaited_with(
            position=MTMount.ParkPosition.HORIZON, timeout=self.mtcs.long_timeout
        )

    async def test_unpark_mount(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        await self.mtcs.unpark_mount()

        self.mtcs.rem.mtmount.cmd_unpark.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_slew_to_m1_cover_operational_range(self) -> None:
        self._mtmount_tel_azimuth.actualPosition = 0.0
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el - 1.0
        )
        self._mtrotator_tel_rotation.actualPosition = 0.0

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        await self.mtcs.slew_to_m1_cover_operational_range()

        # Assert mtptg command call from point_azel
        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_called_with(
            targetName="Mirror covers operation",
            azDegs=self._mtmount_tel_azimuth.actualPosition,
            elDegs=self.mtcs.tel_operate_mirror_covers_el,
            rotPA=self._mtrotator_tel_rotation.actualPosition,
        )

    async def test_close_m1_cover_when_deployed(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.DEPLOYED
        )

        await self.mtcs.close_m1_cover()

        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_not_called()
        self.mtcs.rem.mtmount.cmd_closeMirrorCovers.start.assert_not_awaited()

    async def test_close_m1_cover_when_retracted(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.RETRACTED
        )
        # Safe elevation for mirror covers operation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el + 1.0
        )

        await self.mtcs.close_m1_cover()

        assert await self.mtcs.in_m1_cover_operational_range()
        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_not_called()
        self.mtcs.rem.mtmount.cmd_closeMirrorCovers.start.assert_awaited_with(
            timeout=self.mtcs.long_long_timeout
        )

    async def test_close_m1_cover_when_retracted_below_el_limit(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.RETRACTED
        )
        # Unsafe elevation for mirror covers operation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el - 1.0
        )
        self._mtmount_tel_azimuth.actualPosition = 0.0
        self._mtrotator_tel_rotation.actualPosition = 0.0

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        await self.mtcs.close_m1_cover()

        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_called_with(
            targetName="Mirror covers operation",
            azDegs=self._mtmount_tel_azimuth.actualPosition,
            elDegs=self.mtcs.tel_operate_mirror_covers_el,
            rotPA=self._mtrotator_tel_rotation.actualPosition,
        )

        # After close_m1_cover, it is now in operational range
        assert await self.mtcs.in_m1_cover_operational_range()

        self.mtcs.rem.mtmount.cmd_closeMirrorCovers.start.assert_awaited_with(
            timeout=self.mtcs.long_long_timeout
        )

    async def test_close_m1_cover_wrong_system_state(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.LOST
        )
        exception_message = (
            f"Mirror covers in {xml.enums.MTMount.DeployableMotionState.LOST!r} state. "
            f"Expected {xml.enums.MTMount.DeployableMotionState.RETRACTED!r} or "
            f"{xml.enums.MTMount.DeployableMotionState.DEPLOYED!r}"
        )

        with pytest.raises(RuntimeError, match=exception_message):
            await self.mtcs.close_m1_cover()

    async def test_close_m1_cover_wrong_motion_state(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.LOST
        )
        cover_state = self._mtmount_evt_mirror_covers_motion_state
        exception_message = (
            f"Mirror covers in {MTMount.DeployableMotionState(cover_state.state)!r} "
            f"state. Expected {MTMount.DeployableMotionState.RETRACTED!r} or "
            f"{MTMount.DeployableMotionState.DEPLOYED!r}"
        )

        with pytest.raises(RuntimeError, match=exception_message):
            await self.mtcs.close_m1_cover()

    async def test_open_m1_cover_when_retracted(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.RETRACTED
        )

        await self.mtcs.open_m1_cover()

        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_not_called()
        self.mtcs.rem.mtmount.cmd_openMirrorCovers.set_start.assert_not_awaited()

    async def test_open_m1_cover_when_deployed(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.DEPLOYED
        )
        # Safe elevation for mirror covers operation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el + 1.0
        )

        await self.mtcs.open_m1_cover()

        assert await self.mtcs.in_m1_cover_operational_range()
        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_not_called()
        self.mtcs.rem.mtmount.cmd_openMirrorCovers.set_start.assert_awaited_with(
            leaf=MTMount.MirrorCover.ALL, timeout=self.mtcs.long_long_timeout
        )

    async def test_open_m1_cover_when_deployed_below_el_limit(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.DEPLOYED
        )
        # Unsafe elevation for mirror covers operation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_mirror_covers_el - 1.0
        )
        self._mtmount_tel_azimuth.actualPosition = 0.0
        self._mtrotator_tel_rotation.actualPosition = 0.0

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        await self.mtcs.open_m1_cover()

        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_called_with(
            targetName="Mirror covers operation",
            azDegs=self._mtmount_tel_azimuth.actualPosition,
            elDegs=self.mtcs.tel_operate_mirror_covers_el,
            rotPA=self._mtrotator_tel_rotation.actualPosition,
        )

        # After open_m1_cover, it is now in operational range
        assert await self.mtcs.in_m1_cover_operational_range()

        self.mtcs.rem.mtmount.cmd_openMirrorCovers.set_start.assert_awaited_with(
            leaf=MTMount.MirrorCover.ALL, timeout=self.mtcs.long_long_timeout
        )

    async def test_open_m1_cover_wrong_system_state(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.LOST
        )
        exception_message = (
            f"Mirror covers in {xml.enums.MTMount.DeployableMotionState.LOST!r} "
            f"state. Expected {MTMount.DeployableMotionState.RETRACTED!r} or "
            f"{MTMount.DeployableMotionState.DEPLOYED!r}"
        )

        with pytest.raises(RuntimeError, match=exception_message):
            await self.mtcs.open_m1_cover()

    async def test_open_m1_cover_wrong_motion_state(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            xml.enums.MTMount.DeployableMotionState.LOST
        )
        cover_state = self._mtmount_evt_mirror_covers_motion_state
        exception_message = (
            f"Mirror covers in {MTMount.DeployableMotionState(cover_state.state)!r} "
            f"state. Expected {MTMount.DeployableMotionState.RETRACTED!r} or "
            f"{MTMount.DeployableMotionState.DEPLOYED!r}"
        )

        with pytest.raises(RuntimeError, match=exception_message):
            await self.mtcs.open_m1_cover()

    async def test_home_dome(self) -> None:
        physical_az = 320
        self._mtdome_tel_azimuth.positionActual = 300

        offset = physical_az - self._mtdome_tel_azimuth.positionActual

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        await self.mtcs.home_dome(physical_az)

        self.mtcs.rem.mtdome.evt_azMotion.flush.assert_called()

        self.mtcs.rem.mtdome.cmd_moveAz.set_start.assert_awaited_with(
            position=self.mtcs.home_dome_az - offset,
            velocity=0.0,
            timeout=self.mtcs.long_long_timeout,
        )

        assert self.mtcs.rem.mtdome.evt_azMotion.inPosition

        self.mtcs.rem.mtdome.cmd_stop.set_start.assert_awaited_with(
            engageBrakes=True,
            subSystemIds=MTDome.SubSystemId.AMCS,
            timeout=self.mtcs.long_long_timeout,
        )

        self.mtcs.rem.mtdome.cmd_setZeroAz.start.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        assert self._mtdome_tel_azimuth.positionActual == 0.0

    async def test_open_dome_shutter_when_m1_cover_deployed_and_wrong_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.DEPLOYED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        await self.mtcs.open_dome_shutter()
        self.mtcs.rem.mtdome.cmd_openShutter.start.assert_awaited()

    async def test_open_dome_shutter_when_m1_cover_retracted_and_ok_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el - 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.STOPPED_BRAKED,
        ]

        await self.mtcs.open_dome_shutter()
        self.mtcs.rem.mtdome.cmd_openShutter.start.assert_awaited()

    async def test_open_dome_shutter_when_m1_cover_retracted_and_wrong_el(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        with pytest.raises(RuntimeError):
            await self.mtcs.open_dome_shutter()

    async def test_open_dome_shutter_when_forced(self) -> None:
        self._mtmount_evt_mirror_covers_motion_state.state = (
            MTMount.DeployableMotionState.RETRACTED
        )
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.tel_operate_dome_shutter_el + 1.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        await self.mtcs.open_dome_shutter(force=True)
        self.mtcs.rem.mtdome.cmd_openShutter.start.assert_awaited()

    async def test_open_dome_shutter_when_open(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]

        await self.mtcs.open_dome_shutter()
        self.mtcs.rem.mtdome.cmd_openShutter.start.assert_not_awaited()

    async def test_open_dome_shutter_wrong_state(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.ERROR,
            MTDome.MotionState.ERROR,
        ]
        with pytest.raises(RuntimeError):
            await self.mtcs.open_dome_shutter()

    async def test_open_dome_wrong_state_but_forced(self) -> None:
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.ERROR,
            MTDome.MotionState.ERROR,
        ]

        await self.mtcs.open_dome_shutter(force=True)
        self.mtcs.rem.mtdome.cmd_openShutter.start.assert_awaited()

    async def test_get_enabled_dome_louvers(self) -> None:
        self._mtdome_evt_louvers_motion.state[MTDome.Louver.A1 - 1] = (
            MTDome.MotionState.DISABLED
        )
        self._mtdome_evt_louvers_motion.state[MTDome.Louver.D3 - 1] = (
            MTDome.MotionState.DISABLED
        )

        enabled_louvers = await self.mtcs.get_enabled_dome_louvers()

        assert MTDome.Louver.A1 not in enabled_louvers
        assert MTDome.Louver.D3 not in enabled_louvers
        assert len(enabled_louvers) == len(MTDome.Louver) - 2

    async def test_assert_dome_louvers_enabled_raises_when_disabled(self) -> None:
        self._mtdome_evt_louvers_motion.state[MTDome.Louver.A1 - 1] = (
            MTDome.MotionState.DISABLED
        )

        # Neither of these is disabled: should not raise.
        await self.mtcs.assert_dome_louvers_enabled(["B1", "C1"])

        with pytest.raises(RuntimeError):
            await self.mtcs.assert_dome_louvers_enabled(["A1", "B1"])

    async def test_open_dome_louvers(self) -> None:
        await self.mtcs.open_dome_louvers({"A1": 100.0, "B2": 50.0})

        expected_position = [-1.0] * len(MTDome.Louver)
        expected_position[MTDome.Louver.A1 - 1] = 100.0
        expected_position[MTDome.Louver.B2 - 1] = 50.0
        self.mtcs.rem.mtdome.cmd_setLouvers.set_start.assert_awaited_with(
            position=expected_position, timeout=self.mtcs.long_timeout
        )

    async def test_open_dome_louvers_raises_when_requested_louver_disabled(
        self,
    ) -> None:
        self._mtdome_evt_louvers_motion.state[MTDome.Louver.A1 - 1] = (
            MTDome.MotionState.DISABLED
        )

        with pytest.raises(RuntimeError):
            await self.mtcs.open_dome_louvers({"A1": 100.0})

        self.mtcs.rem.mtdome.cmd_setLouvers.set_start.assert_not_awaited()

    async def test_close_dome_louvers_when_open(self) -> None:
        self._mtdome_evt_louvers_motion.state = [MTDome.MotionState.OPEN] * len(
            MTDome.Louver
        )
        self._mtdome_evt_louvers_motion.inPosition = [True] * len(MTDome.Louver)

        await self.mtcs.close_dome_louvers()

        self.mtcs.rem.mtdome.cmd_closeLouvers.start.assert_awaited()

    async def test_close_dome_louvers_when_already_closed(self) -> None:
        self._mtdome_evt_louvers_motion.state = [MTDome.MotionState.CLOSED] * len(
            MTDome.Louver
        )
        self._mtdome_evt_louvers_motion.inPosition = [True] * len(MTDome.Louver)

        await self.mtcs.close_dome_louvers()

        self.mtcs.rem.mtdome.cmd_closeLouvers.start.assert_not_awaited()

    async def test_wait_for_louvers_in_position_loops_until_settled(self) -> None:
        self._mtdome_evt_louvers_motion = types.SimpleNamespace(
            state=[MTDome.MotionState.ENABLED] * len(MTDome.Louver),
            inPosition=[False] * len(MTDome.Louver),
        )
        settled_state = types.SimpleNamespace(
            state=[MTDome.MotionState.ENABLED] * len(MTDome.Louver),
            inPosition=[True] * len(MTDome.Louver),
        )
        self.mtcs.rem.mtdome.evt_louversMotion.next = unittest.mock.AsyncMock(
            return_value=settled_state
        )

        await self.mtcs.wait_for_louvers_in_position(timeout=5.0)

        self.mtcs.rem.mtdome.evt_louversMotion.next.assert_awaited()

    async def test_wait_for_louvers_in_position_raises_on_error_state(self) -> None:
        self._mtdome_evt_louvers_motion = types.SimpleNamespace(
            state=[MTDome.MotionState.ENABLED] * len(MTDome.Louver),
            inPosition=[False] * len(MTDome.Louver),
        )
        error_state = types.SimpleNamespace(
            state=[MTDome.MotionState.ERROR] * len(MTDome.Louver),
            inPosition=[False] * len(MTDome.Louver),
        )
        self.mtcs.rem.mtdome.evt_louversMotion.next = unittest.mock.AsyncMock(
            return_value=error_state
        )

        with pytest.raises(RuntimeError):
            await self.mtcs.wait_for_louvers_in_position(timeout=5.0)

    async def test_prepare_for_flatfield(self) -> None:
        await self.mtcs.enable()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()

        # Assert it raises if below safe elevation.
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.m1m3_tel_min_el_to_raise - 5.0
        )
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]
        with pytest.raises(RuntimeError):
            with unittest.mock.patch.object(
                self.mtcs,
                "close_m1_cover",
                new=unittest.mock.AsyncMock(),
            ):
                await self.mtcs.prepare_for_flatfield()

        # Make shutter state look open so close_dome path is valid and keep
        # the telescope above the safe elevation for raising M1M3.
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]
        # Start dome in a valid, non-parked state to exercise the park logic
        # (and ensure flush gets called) while avoiding UNDETERMINED.
        self._mtdome_evt_az_motion.state = MTDome.MotionState.MOVING
        self._mtdome_evt_az_motion.inPosition = False
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.m1m3_tel_min_el_to_raise + 5.0
        )

        try:
            await self.mtcs.prepare_for_flatfield()
        finally:
            self.mtcs.check = original_check

        # Assert dome reaches the parked azimuth position
        self.mtcs.rem.mtdome.evt_azMotion.flush.assert_called()
        self.mtcs.rem.mtdome.cmd_park.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

        # Assert mtdome final state is PARKED
        az_motion = await self.mtcs.rem.mtdome.evt_azMotion.aget(
            timeout=self.mtcs.fast_timeout
        )
        assert self.mtcs.rem.mtdome.evt_azMotion.inPosition
        assert az_motion.state == MTDome.MotionState.PARKED

        # Assert dome following mode is disabled
        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_awaited_with(
            enable=False, timeout=self.mtcs.fast_timeout
        )
        assert not await self.mtcs.check_dome_following()

        # Assert mtm2 balance system final state is set
        assert self._mtm2_evt_force_balance_system_status.status

        # Assert final state of dome shutter is CLOSED
        assert self._mtdome_evt_shutter_motion.state == [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        # Assert mtm1m3 is raised
        self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
            raiseM1M3=True, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.m1m3_raise_timeout
        )
        assert self._mtm1m3_evt_detailed_state.detailedState in (
            MTM1M3.DetailedStates.ACTIVE,
            MTM1M3.DetailedStates.ACTIVEENGINEERING,
        )

        # Assert home both axes command is called
        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_awaited_with(
            timeout=self.mtcs.home_both_axes_timeout
        )

        # Assert m1m3 force balance system is enabled and not in eng mode
        assert self._mtm1m3_evt_force_actuator_state.balanceForcesApplied
        assert not await self.mtcs.is_m1m3_in_engineering_mode()

        # Assert ccw is following
        assert self._mtmount_evt_cameraCableWrapFollowing.enabled == 1

        # Assert telescope pointed to flat target and rotator stationary
        assert self._mtmount_tel_azimuth.actualPosition == self.mtcs.tel_flat_az
        assert self._mtmount_tel_elevation.actualPosition == self.mtcs.tel_flat_el
        assert self._mtrotator_tel_rotation.actualPosition == 0.0

        # Assert not tracking, rotator stationary
        assert (
            self._mtmount_evt_azimuth_motion_state.state
            == MTMount.AxisMotionState.STOPPED
        )
        assert (
            self._mtmount_evt_elevation_motion_state.state
            == MTMount.AxisMotionState.STOPPED
        )
        assert (
            self._mtrotator_evt_controller_state.enabledSubstate
            == MTRotator.EnabledSubstate.STATIONARY
        )

        # Assert mirror covers are open (retracted)
        assert (
            self._mtmount_evt_mirror_covers_motion_state.state
            == MTMount.DeployableMotionState.RETRACTED
        )

        # Assert compensation mode is enabled
        if getattr(self.mtcs.check, "mthexapod_1", False):
            assert self._mthexapod_1_evt_compensation_mode.enabled
        if getattr(self.mtcs.check, "mthexapod_2", False):
            assert self._mthexapod_2_evt_compensation_mode.enabled

        # Assert target command sent for flat configuration
        self.mtcs.rem.mtptg.cmd_azElTarget.set.assert_called_with(
            targetName="Flat Field",
            azDegs=pytest.approx(self.mtcs.tel_flat_az),
            elDegs=pytest.approx(self.mtcs.tel_flat_el),
            rotPA=pytest.approx(0.0),
        )

    async def test_prepare_for_onsky(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()

        try:
            await self.mtcs.prepare_for_onsky()
        finally:
            self.mtcs.check = original_check

        # Stop at the beginning, after the slew, and before opening the covers.
        assert self.mtcs.rem.mtptg.cmd_stopTracking.start.await_count == 3

        # Assert dome reaches the open azimuth position
        self.mtcs.rem.mtdome.evt_azMotion.flush.assert_called()

        self.mtcs.rem.mtdome.cmd_moveAz.set_start.assert_awaited_with(
            position=self.mtcs.dome_open_az,
            velocity=0.0,
            timeout=self.mtcs.long_long_timeout,
        )

        # Assert mtdome final state
        az_motion = await self.mtcs.rem.mtdome.evt_azMotion.aget(
            timeout=self.mtcs.fast_timeout
        )

        assert self.mtcs.rem.mtdome.evt_azMotion.inPosition
        assert az_motion.state == MTDome.MotionState.ENABLED

        # Assert that the dome following mode is enabled
        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_awaited_with(
            enable=True, timeout=self.mtcs.fast_timeout
        )

        self.mtcs._mtdometrajectory_dome_following = True

        # Assert mtm2 balance system final state is set
        assert self._mtm2_evt_force_balance_system_status.status

        # Assert final state of dome shutter is OPEN
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.OPEN,
        ]

        # Assert mtm1m3 is raised
        self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
            raiseM1M3=True, timeout=self.mtcs.long_timeout
        )

        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.m1m3_raise_timeout
        )

        assert self._mtm1m3_evt_detailed_state.detailedState in (
            MTM1M3.DetailedStates.ACTIVE,
            MTM1M3.DetailedStates.ACTIVEENGINEERING,
        )

        # Assert home both axes command is called
        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_awaited_once_with(
            timeout=self.mtcs.home_both_axes_timeout
        )

        # Assert m1m3 force balance system is enabled m1m3
        assert self._mtm1m3_evt_force_actuator_state.balanceForcesApplied

        # Assert m1m3 not in engineering mode
        assert not await self.mtcs.is_m1m3_in_engineering_mode()

        # Assert ccw is following
        assert self._mtmount_evt_cameraCableWrapFollowing.enabled == 1

        assert self._mtmount_tel_azimuth.actualPosition == self.mtcs.tel_open_az
        assert self._mtmount_tel_elevation.actualPosition == self.mtcs.tel_open_el
        assert self._mtrotator_tel_rotation.actualPosition == self.mtcs.tel_park_rot

        # Assert not tracking, rotator stationary
        assert (
            self._mtmount_evt_azimuth_motion_state.state
            == MTMount.AxisMotionState.STOPPED
        )
        assert (
            self._mtmount_evt_elevation_motion_state.state
            == MTMount.AxisMotionState.STOPPED
        )
        assert (
            self._mtrotator_evt_controller_state.enabledSubstate
            == MTRotator.EnabledSubstate.STATIONARY
        )

        # Assert mirror covers are closed
        assert (
            self._mtmount_evt_mirror_covers_motion_state.state
            == MTMount.DeployableMotionState.RETRACTED
        )

        # Assert compensation mode is enabled
        if getattr(self.mtcs.check, "mthexapod_1", False):
            assert self._mthexapod_1_evt_compensation_mode.enabled
        if getattr(self.mtcs.check, "mthexapod_2", False):
            assert self._mthexapod_2_evt_compensation_mode.enabled

        # Assert dome following enabled
        assert self.mtcs._mtdometrajectory_dome_following

        # Assert it raise an exception if the el is below safe elevation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.m1m3_tel_min_el_to_raise - 5.0
        )
        if (
            self._mtmount_tel_elevation.actualPosition
            < self.mtcs.m1m3_tel_min_el_to_raise
        ):
            with pytest.raises(RuntimeError):
                await self.mtcs.prepare_for_onsky()

        # Assert mtmount elevation is above the safe elevation
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.m1m3_tel_min_el_to_raise + 1.0
        )
        assert (
            self._mtmount_tel_elevation.actualPosition
            >= self.mtcs.tel_operate_dome_shutter_el
        )

    async def test_prepare_for_telescope_and_dome_checkout(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()
        self._mtmount_tel_elevation.actualPosition = 70.0
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.CLOSED,
            MTDome.MotionState.CLOSED,
        ]

        call_order = unittest.mock.Mock()

        try:
            with unittest.mock.patch.object(
                self.mtcs,
                "stop_tracking",
                wraps=self.mtcs.stop_tracking,
            ) as stop_tracking, unittest.mock.patch.object(
                self.mtcs,
                "disable_dome_following",
                wraps=self.mtcs.disable_dome_following,
            ) as disable_dome_following, unittest.mock.patch.object(
                self.mtcs, "unpark_dome", new=unittest.mock.AsyncMock()
            ) as unpark_dome, unittest.mock.patch.object(
                self.mtcs, "point_azel", new=unittest.mock.AsyncMock()
            ) as point_azel, unittest.mock.patch.object(
                self.mtcs, "slew_dome_to", new=unittest.mock.AsyncMock()
            ) as slew_dome_to, unittest.mock.patch.object(
                self.mtcs,
                "enable_dome_following",
                wraps=self.mtcs.enable_dome_following,
            ) as enable_dome_following:
                call_order.attach_mock(stop_tracking, "stop_tracking")
                call_order.attach_mock(disable_dome_following, "disable_dome_following")
                call_order.attach_mock(unpark_dome, "unpark_dome")
                call_order.attach_mock(point_azel, "point_azel")
                call_order.attach_mock(slew_dome_to, "slew_dome_to")
                call_order.attach_mock(enable_dome_following, "enable_dome_following")
                warnings = await self.mtcs.prepare_for_telescope_and_dome_checkout(
                    check_dome=True,
                    homing_attempts=3,
                )
        finally:
            self.mtcs.check = original_check

        assert set(warnings) == {
            "ACCELERATIONFORCES",
            "BALANCEFORCES",
            "BOOSTERVALVES",
            "VELOCITYFORCES",
        }
        assert self._mtm2_evt_force_balance_system_status.status
        assert self._mtm1m3_evt_force_actuator_state.balanceForcesApplied
        assert not await self.mtcs.is_m1m3_in_engineering_mode()
        assert self._mtmount_evt_cameraCableWrapFollowing.enabled == 1
        assert (
            self._mtmount_evt_mirror_covers_motion_state.state
            == MTMount.DeployableMotionState.DEPLOYED
        )
        assert self._mthexapod_1_evt_compensation_mode.enabled
        assert self._mthexapod_2_evt_compensation_mode.enabled
        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_awaited_once_with(
            timeout=self.mtcs.home_both_axes_timeout
        )
        point_azel.assert_awaited_once_with(
            target_name="CheckoutSetup",
            az=self.mtcs.tel_park_az,
            el=self.mtcs.tel_park_el,
            rot_tel=self.mtcs.tel_park_rot,
            wait_dome=False,
        )
        assert await self.mtcs.check_dome_following()
        assert call_order.mock_calls == [
            unittest.mock.call.stop_tracking(),
            unittest.mock.call.disable_dome_following(),
            unittest.mock.call.unpark_dome(),
            unittest.mock.call.point_azel(
                target_name="CheckoutSetup",
                az=self.mtcs.tel_park_az,
                el=self.mtcs.tel_park_el,
                rot_tel=self.mtcs.tel_park_rot,
                wait_dome=False,
            ),
            unittest.mock.call.stop_tracking(),
            unittest.mock.call.slew_dome_to(az=self.mtcs.tel_park_az),
            unittest.mock.call.enable_dome_following(),
        ]

    async def test_prepare_for_telescope_and_dome_checkout_without_dome(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()
        self.mtcs.check.mtdome = False
        self.mtcs.check.mtdometrajectory = False
        self.mtcs.check.mthexapod_1 = False
        self.mtcs.check.mthexapod_2 = False
        self._mtmount_tel_elevation.actualPosition = 70.0

        try:
            await self.mtcs.prepare_for_telescope_and_dome_checkout(check_dome=False)
        finally:
            self.mtcs.check = original_check

        self.mtcs.rem.mtdome.cmd_moveAz.set_start.assert_not_awaited()
        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_awaited_once_with(
            enable=False, timeout=self.mtcs.fast_timeout
        )
        assert not await self.mtcs.check_dome_following()
        assert self._mtmount_tel_azimuth.actualPosition == self.mtcs.tel_park_az
        assert self._mtmount_tel_elevation.actualPosition == self.mtcs.tel_park_el
        assert self._mtrotator_tel_rotation.actualPosition == self.mtcs.tel_park_rot
        assert not self._mthexapod_1_evt_compensation_mode.enabled
        assert not self._mthexapod_2_evt_compensation_mode.enabled

    async def test_disable_dome_following_only_if_enabled(self) -> None:
        with unittest.mock.patch.object(
            self.mtcs,
            "get_state",
            new=unittest.mock.AsyncMock(return_value=salobj.State.ENABLED),
        ) as get_state:
            await self.mtcs.disable_dome_following(only_if_enabled=True)

        get_state.assert_awaited_once_with(self.mtcs.dome_trajectory_name)
        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_awaited_once_with(
            enable=False, timeout=self.mtcs.fast_timeout
        )

    async def test_disable_dome_following_only_if_enabled_skips_disabled(self) -> None:
        with unittest.mock.patch.object(
            self.mtcs,
            "get_state",
            new=unittest.mock.AsyncMock(return_value=salobj.State.STANDBY),
        ):
            await self.mtcs.disable_dome_following(only_if_enabled=True)

        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_not_awaited()

    async def test_disable_dome_following_only_if_enabled_skips_unavailable(
        self,
    ) -> None:
        with unittest.mock.patch.object(
            self.mtcs,
            "get_state",
            new=unittest.mock.AsyncMock(side_effect=RuntimeError("Unavailable")),
        ):
            await self.mtcs.disable_dome_following(only_if_enabled=True)

        self.mtcs.rem.mtdometrajectory.cmd_setFollowingMode.set_start.assert_not_awaited()

    async def test_prepare_for_telescope_and_dome_checkout_unsafe_elevation(
        self,
    ) -> None:
        self._mtmount_tel_elevation.actualPosition = (
            self.mtcs.m1m3_tel_min_el_to_raise - 1.0
        )

        with unittest.mock.patch.object(
            self.mtcs, "assert_all_enabled", new=unittest.mock.AsyncMock()
        ), unittest.mock.patch.object(
            self.mtcs, "stop_tracking", new=unittest.mock.AsyncMock()
        ), unittest.mock.patch.object(
            self.mtcs,
            "enable_m2_balance_system",
            new=unittest.mock.AsyncMock(),
        ), unittest.mock.patch.object(
            self.mtcs, "close_m1_cover", new=unittest.mock.AsyncMock()
        ) as close_m1_cover:
            with pytest.raises(RuntimeError, match="below the minimum safe elevation"):
                await self.mtcs.prepare_for_telescope_and_dome_checkout(check_dome=True)

        close_m1_cover.assert_not_awaited()

    async def test_prepare_for_telescope_and_dome_checkout_requires_closed_shutters(
        self,
    ) -> None:
        self._mtmount_tel_elevation.actualPosition = 70.0
        self._mtdome_evt_shutter_motion.state = [
            MTDome.MotionState.OPEN,
            MTDome.MotionState.CLOSED,
        ]

        with unittest.mock.patch.object(
            self.mtcs, "assert_all_enabled", new=unittest.mock.AsyncMock()
        ), unittest.mock.patch.object(
            self.mtcs, "stop_tracking", new=unittest.mock.AsyncMock()
        ), unittest.mock.patch.object(
            self.mtcs,
            "enable_m2_balance_system",
            new=unittest.mock.AsyncMock(),
        ), unittest.mock.patch.object(
            self.mtcs, "close_m1_cover", new=unittest.mock.AsyncMock()
        ):
            with pytest.raises(AssertionError, match="shutters must be closed"):
                await self.mtcs.prepare_for_telescope_and_dome_checkout(check_dome=True)

    async def test_set_telescope_and_dome_checkout_final_state(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()
        self._mtdometrajectory_dome_following.enabled = True
        self._mtdome_evt_az_motion.state = MTDome.MotionState.ENABLED
        self._mtdome_evt_az_motion.inPosition = True
        self.mtcs.rem.mtptg.cmd_stopTracking.start.reset_mock()

        try:
            with unittest.mock.patch.object(
                self.mtcs, "point_azel", wraps=self.mtcs.point_azel
            ) as point_azel:
                await self.mtcs.set_telescope_and_dome_checkout_final_state(
                    check_dome=True
                )
        finally:
            self.mtcs.check = original_check

        point_azel.assert_awaited_once_with(
            target_name="CheckoutFinal",
            az=self.mtcs.tel_park_az,
            el=self.mtcs.tel_park_el,
            rot_tel=self.mtcs.tel_park_rot,
            wait_dome=False,
        )
        assert self._mtmount_tel_azimuth.actualPosition == self.mtcs.tel_park_az
        assert self._mtmount_tel_elevation.actualPosition == self.mtcs.tel_park_el
        assert self._mtrotator_tel_rotation.actualPosition == self.mtcs.tel_park_rot
        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        assert not self._mtdometrajectory_dome_following.enabled
        az_motion = await self.mtcs.rem.mtdome.evt_azMotion.aget(
            timeout=self.mtcs.fast_timeout
        )
        assert az_motion.state == MTDome.MotionState.PARKED
        assert az_motion.inPosition

    async def test_set_telescope_and_dome_checkout_final_state_without_dome(
        self,
    ) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()
        self.mtcs.check.mtdome = False
        self.mtcs.check.mtdometrajectory = False
        self._mtdometrajectory_dome_following.enabled = True
        self.mtcs.rem.mtptg.cmd_stopTracking.start.reset_mock()
        self.mtcs.rem.mtdome.cmd_park.start.reset_mock()

        try:
            await self.mtcs.set_telescope_and_dome_checkout_final_state(
                check_dome=False
            )
        finally:
            self.mtcs.check = original_check

        assert self._mtmount_tel_azimuth.actualPosition == self.mtcs.tel_park_az
        assert self._mtmount_tel_elevation.actualPosition == self.mtcs.tel_park_el
        assert self._mtrotator_tel_rotation.actualPosition == self.mtcs.tel_park_rot
        self.mtcs.rem.mtptg.cmd_stopTracking.start.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        assert not await self.mtcs.check_dome_following()
        self.mtcs.rem.mtdome.cmd_park.start.assert_not_awaited()

    async def test_prepare_for_onsky_with_target_position(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        target_az = 155.0
        target_el = 65.0
        target_rot = 5.0

        original_check = copy.copy(self.mtcs.check)
        self.mtcs.check = self.get_all_checks()

        try:
            await self.mtcs.prepare_for_onsky(
                target_az=target_az,
                target_el=target_el,
                target_rot=target_rot,
            )
        finally:
            self.mtcs.check = original_check

        self.mtcs.rem.mtdome.cmd_moveAz.set_start.assert_awaited_with(
            position=target_az,
            velocity=0.0,
            timeout=self.mtcs.long_long_timeout,
        )

        assert self._mtmount_tel_azimuth.actualPosition == target_az
        assert self._mtmount_tel_elevation.actualPosition == target_el
        assert self._mtrotator_tel_rotation.actualPosition == target_rot

    async def test_prepare_for_onsky_rejects_low_target_elevation(self) -> None:
        with pytest.raises(ValueError):
            await self.mtcs.prepare_for_onsky(
                target_el=self.mtcs.tel_operate_mirror_covers_el - 1.0,
            )

    async def test_prepare_for_onsky_rejects_high_target_elevation(self) -> None:
        with pytest.raises(ValueError):
            await self.mtcs.prepare_for_onsky(
                target_el=self.mtcs.tel_max_el + 1.0,
            )

    async def test_shutdown(self) -> None:
        with pytest.raises(NotImplementedError):
            await self.mtcs.shutdown()

    async def test_stop_all(self) -> None:
        with pytest.raises(NotImplementedError):
            await self.mtcs.stop_all()

    async def test_raise_m1m3(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.PARKED
        )

        await self.mtcs.raise_m1m3()

        self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.flush.assert_called()
        if hasattr(self.mtcs.rem.mtm1m3.cmd_raiseM1M3.DataType(), "raiseM1M3"):
            self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
                raiseM1M3=True, timeout=self.mtcs.long_timeout
            )
        else:
            self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
                timeout=self.mtcs.long_timeout
            )
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.m1m3_raise_timeout
        )

    async def test_raise_m1m3_when_active(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.ACTIVE
        )
        await self.mtcs.raise_m1m3()

        self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.flush.assert_not_called()
        self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_not_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_not_awaited()

    async def test_raise_m1m3_aborted(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.PARKED
        )

        m1m3_raise_task = asyncio.create_task(self.mtcs.raise_m1m3())

        await asyncio.sleep(self.execute_raise_lower_m1m3_time / 2)

        await self.execute_abort_raise_m1m3()

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(m1m3_raise_task, self.mtcs.fast_timeout)

        self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.flush.assert_called()
        if hasattr(self.mtcs.rem.mtm1m3.cmd_raiseM1M3.DataType(), "raiseM1M3"):
            self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
                raiseM1M3=True, timeout=self.mtcs.long_timeout
            )
        else:
            self.mtcs.rem.mtm1m3.cmd_raiseM1M3.set_start.assert_awaited_with(
                timeout=self.mtcs.long_timeout
            )
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.m1m3_raise_timeout
        )

    async def test_assert_m1m3_detailed_state(self) -> None:
        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.ACTIVE
        )

        for m1m3_detailed_state in xml.enums.MTM1M3.DetailedStates:
            self.log.debug(f"{m1m3_detailed_state!r}")
            if m1m3_detailed_state != xml.enums.MTM1M3.DetailedStates.ACTIVE:
                with pytest.raises(AssertionError):
                    await self.mtcs.assert_m1m3_detailed_state(
                        detailed_states={m1m3_detailed_state}
                    )
            else:
                assert (
                    await self.mtcs.assert_m1m3_detailed_state({m1m3_detailed_state})
                    is None
                )
            self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            self.mtcs.rem.mtm1m3.evt_detailedState.aget.reset_mock()

    async def test_raise_m1m3_not_raisable(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        for m1m3_detailed_state in xml.enums.MTM1M3.DetailedStates:
            if m1m3_detailed_state not in {
                xml.enums.MTM1M3.DetailedStates.ACTIVE,
                xml.enums.MTM1M3.DetailedStates.ACTIVEENGINEERING,
                xml.enums.MTM1M3.DetailedStates.PARKED,
                xml.enums.MTM1M3.DetailedStates.PARKEDENGINEERING,
            }:
                self.log.debug(
                    f"Test m1m3 raise fails if detailed state is {m1m3_detailed_state!r}"
                )
                self._mtm1m3_evt_detailed_state.detailedState = m1m3_detailed_state

                with pytest.raises(RuntimeError):
                    await self.mtcs.raise_m1m3()

    async def test_lower_m1m3_when_active(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.ACTIVE
        )

        await self.mtcs.lower_m1m3()

        self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.flush.assert_called()
        if hasattr(self.mtcs.rem.mtm1m3.cmd_lowerM1M3.DataType(), "lowerM1M3"):
            self.mtcs.rem.mtm1m3.cmd_lowerM1M3.set_start.assert_awaited_with(
                lowerM1M3=True, timeout=self.mtcs.long_timeout
            )
        else:
            self.mtcs.rem.mtm1m3.cmd_lowerM1M3.set_start.assert_awaited_with(
                timeout=self.mtcs.long_timeout
            )
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.m1m3_raise_timeout
        )

    async def test_lower_m1m3_when_parked(self) -> None:
        await self.mtcs.lower_m1m3()

        self.mtcs.rem.mtm1m3.evt_detailedState.aget.assert_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.flush.assert_not_called()
        self.mtcs.rem.mtm1m3.cmd_lowerM1M3.set_start.assert_not_awaited()
        self.mtcs.rem.mtm1m3.evt_detailedState.next.assert_not_awaited()

    async def test_lower_m1m3_not_lowerable(self) -> None:
        for m1m3_detailed_state in xml.enums.MTM1M3.DetailedStates:
            if m1m3_detailed_state not in {
                xml.enums.MTM1M3.DetailedStates.ACTIVE,
                xml.enums.MTM1M3.DetailedStates.ACTIVEENGINEERING,
                xml.enums.MTM1M3.DetailedStates.PARKED,
                xml.enums.MTM1M3.DetailedStates.PARKEDENGINEERING,
            }:
                self.log.debug(
                    f"Test m1m3 raise fails is detailed state is {m1m3_detailed_state!r}"
                )
                self._mtm1m3_evt_detailed_state.detailedState = m1m3_detailed_state

                with pytest.raises(RuntimeError):
                    await self.mtcs.raise_m1m3()

    async def test_abort_raise_m1m3(self) -> None:
        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.RAISING
        )

        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        await self.mtcs.abort_raise_m1m3()

        self.mtcs.rem.mtm1m3.cmd_abortRaiseM1M3.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )
        assert (
            self._mtm1m3_evt_detailed_state.detailedState
            == xml.enums.MTM1M3.DetailedStates.PARKED
        )

    async def test_abort_raise_m1m3_active(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.ACTIVE
        )

        with pytest.raises(RuntimeError):
            await self.mtcs.abort_raise_m1m3()

        self.mtcs.rem.mtm1m3.cmd_abortRaiseM1M3.start.assert_not_awaited()

    async def test_abort_raise_m1m3_parked(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        self._mtm1m3_evt_detailed_state.detailedState = (
            xml.enums.MTM1M3.DetailedStates.PARKED
        )

        await self.mtcs.abort_raise_m1m3()

        self.mtcs.rem.mtm1m3.cmd_abortRaiseM1M3.start.assert_not_awaited()

    async def test_enable_m1m3_balance_system_when_disabled(self) -> None:
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = False

        await self.mtcs.enable_m1m3_balance_system()

        self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
        self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.long_long_timeout
        )

        self.mtcs.rem.mtm1m3.cmd_enableHardpointCorrections.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_enable_m1m3_balance_system_when_enabled(self) -> None:
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = True

        # Check that it logs a warning...
        with self.assertLogs(self.log.name, level=logging.WARNING):
            await self.mtcs.enable_m1m3_balance_system()

        self.mtcs.rem.mtm1m3.cmd_enableHardpointCorrections.start.assert_not_awaited()

    async def test_disable_m1m3_balance_system_when_enabled(self) -> None:
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = True
        await self.mtcs.disable_m1m3_balance_system()

        self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
        self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.long_long_timeout
        )

        self.mtcs.rem.mtm1m3.cmd_disableHardpointCorrections.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_disable_m1m3_balance_system_when_disabled(self) -> None:
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = False

        # Check that it logs a warning...
        with self.assertLogs(self.log.name, level=logging.WARNING):
            await self.mtcs.disable_m1m3_balance_system()

        self.mtcs.rem.mtm1m3.cmd_disableHardpointCorrections.start.assert_not_awaited()

    async def test_wait_m1m3_force_balance_system(self) -> None:
        await self._execute_enable_hardpoint_corrections()

        # Use a shorter timeout on wait_for than in the call to
        # wait_m1m3_force_balance_system. This will cause the call to timeout
        # if the call does not finish in the appropriate time (which is about)
        # 1 second shorter than fast_timeout.
        await asyncio.wait_for(
            self.mtcs.wait_m1m3_force_balance_system(timeout=self.mtcs.long_timeout),
            timeout=self.mtcs.fast_timeout,
        )

    async def test_wait_m1m3_force_balance_system_fail_when_off(self) -> None:
        with self.assertLogs(self.log.name, level=logging.WARNING), pytest.raises(
            RuntimeError
        ):
            await self.mtcs.wait_m1m3_force_balance_system(
                timeout=self.mtcs.long_timeout
            )

    async def test_reset_m1m3_forces(self) -> None:
        await self.mtcs.reset_m1m3_forces()

        self.mtcs.rem.mtm1m3.cmd_clearActiveOpticForces.start.assert_awaited_once()
        self.mtcs.rem.mtm1m3.cmd_clearActiveOpticForces.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_is_m1m3_in_engineering_mode(self) -> None:
        m1m3_engineering_states = self.mtcs.m1m3_engineering_states
        m1m3_non_engineering_states = {
            val
            for val in xml.enums.MTM1M3.DetailedStates
            if val not in m1m3_engineering_states
        }

        for detailed_state in m1m3_engineering_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            assert await self.mtcs.is_m1m3_in_engineering_mode()

        for detailed_state in m1m3_non_engineering_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            assert not await self.mtcs.is_m1m3_in_engineering_mode()

    async def test_enter_m1m3_engineering_mode_in_eng_mode(self) -> None:
        for detailed_state in self.mtcs.m1m3_engineering_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state

            await self.mtcs.enter_m1m3_engineering_mode()
            assert await self.mtcs.is_m1m3_in_engineering_mode()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_not_awaited()

    async def test_enter_m1m3_engineering_mode_not_in_eng_mode(self) -> None:
        m1m3_engineering_states = self.mtcs.m1m3_engineering_states
        valid_base_states = [
            MTM1M3.DetailedStates.PARKED,
            MTM1M3.DetailedStates.ACTIVE,
        ]
        m1m3_non_engineering_states = {
            val for val in MTM1M3.DetailedStates if val not in m1m3_engineering_states
        }
        # Test valid transitions
        for detailed_state in valid_base_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            await self.mtcs.enter_m1m3_engineering_mode()
            assert await self.mtcs.is_m1m3_in_engineering_mode()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_awaited_once()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.reset_mock()
        # Test invalid transitions
        for detailed_state in m1m3_non_engineering_states:
            if detailed_state in valid_base_states:
                continue
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            with pytest.raises(RuntimeError):
                await self.mtcs.enter_m1m3_engineering_mode()

    # TODO (DM-39458): Remove this workaround.
    async def test_enter_m1m3_engineering_mode_ignore_cmd_timeout(self) -> None:
        self.mtm1m3_cmd_enter_engineering_timeout = True

        valid_base_states = [
            MTM1M3.DetailedStates.PARKED,
            MTM1M3.DetailedStates.ACTIVE,
        ]
        m1m3_engineering_states = self.mtcs.m1m3_engineering_states
        m1m3_non_engineering_states = {
            val for val in MTM1M3.DetailedStates if val not in m1m3_engineering_states
        }
        # Only test the timeout workaround for valid states
        for detailed_state in valid_base_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            await self.mtcs.enter_m1m3_engineering_mode()
            assert await self.mtcs.is_m1m3_in_engineering_mode()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_awaited_once()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_awaited_with(
                timeout=self.mtcs.long_timeout
            )
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.reset_mock()
        # All other states should fail fast
        for detailed_state in m1m3_non_engineering_states:
            if detailed_state in valid_base_states:
                continue
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            with pytest.raises(RuntimeError):
                await self.mtcs.enter_m1m3_engineering_mode()

    async def test_exit_m1m3_engineering_mode_in_eng_mode(self) -> None:
        # States from which exiting engineering mode is valid
        valid_eng_states = [
            MTM1M3.DetailedStates.PARKEDENGINEERING,
            MTM1M3.DetailedStates.ACTIVEENGINEERING,
        ]
        m1m3_engineering_states = self.mtcs.m1m3_engineering_states
        # Test valid transitions
        for detailed_state in valid_eng_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            await self.mtcs.exit_m1m3_engineering_mode()
            assert not await self.mtcs.is_m1m3_in_engineering_mode()
            self.mtcs.rem.mtm1m3.cmd_exitEngineering.start.assert_awaited_once()
            self.mtcs.rem.mtm1m3.cmd_exitEngineering.start.reset_mock()
        # Test invalid transitions (should raise)
        for detailed_state in m1m3_engineering_states:
            if detailed_state in valid_eng_states:
                continue
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state
            with pytest.raises(RuntimeError):
                await self.mtcs.exit_m1m3_engineering_mode()

    async def test_exit_m1m3_engineering_mode_not_in_eng_mode(self) -> None:
        m1m3_engineering_states = self.mtcs.m1m3_engineering_states
        m1m3_non_engineering_states = {
            val
            for val in xml.enums.MTM1M3.DetailedStates
            if val not in m1m3_engineering_states
        }
        for detailed_state in m1m3_non_engineering_states:
            self._mtm1m3_evt_detailed_state.detailedState = detailed_state

            await self.mtcs.exit_m1m3_engineering_mode()

            assert not await self.mtcs.is_m1m3_in_engineering_mode()
            self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_not_awaited()

    async def test_run_m1m3_hard_point_test(self) -> None:
        await self.mtcs.run_m1m3_hard_point_test(hp=1)

        self.mtcs.rem.mtm1m3.cmd_testHardpoint.set_start.assert_awaited_with(
            hardpointActuator=1,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_hardpointTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.evt_hardpointTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.timeout_hardpoint_test_status,
        )

    async def test_run_m1m3_hard_point_test_failed(self) -> None:
        self.desired_hp_test_final_status = xml.enums.MTM1M3.HardpointTest.FAILED

        with pytest.raises(RuntimeError):
            await self.mtcs.run_m1m3_hard_point_test(hp=1)

        self.mtcs.rem.mtm1m3.cmd_testHardpoint.set_start.assert_awaited_with(
            hardpointActuator=1,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_hardpointTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.evt_hardpointTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.timeout_hardpoint_test_status,
        )

    async def test_run_m1m3_hard_point_test_timeout(self) -> None:
        message = (
            f"No heartbeat received from M1M3 in the last {self.mtcs.timeout_hardpoint_test_status}s"
            " while waiting for hard point data information. Check CSC liveliness."
        )
        with unittest.mock.patch.object(
            self.mtcs.rem.mtm1m3.evt_heartbeat,
            "next",
            side_effect=asyncio.TimeoutError,
        ):
            with pytest.raises(RuntimeError, match=message):
                await self.mtcs.run_m1m3_hard_point_test(hp=1)

    async def test_stop_m1m3_hard_point_test(self) -> None:
        await self.mtcs.stop_m1m3_hard_point_test(hp=1)

        self.mtcs.rem.mtm1m3.cmd_killHardpointTest.set_start.assert_awaited_with(
            hardpointActuator=1,
            timeout=self.mtcs.long_timeout,
        )

    async def test_run_m1m3_actuator_bump_test_default(self) -> None:
        actuator_id = self.mtcs.get_m1m3_actuator_secondary_ids()[0]

        await self.mtcs.run_m1m3_actuator_bump_test(
            actuator_id=actuator_id,
        )
        (
            primary_status,
            secondary_status,
        ) = await self.mtcs.get_m1m3_bump_test_status(actuator_id=actuator_id)

        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=True,
            testSecondary=False,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.PASSED
        assert secondary_status == MTM1M3.BumpTest.NOTTESTED

    async def test_run_m1m3_actuator_bump_test_default_no_secondary(self) -> None:
        actuator_id = 101

        await self.mtcs.run_m1m3_actuator_bump_test(
            actuator_id=actuator_id,
        )
        (
            primary_status,
            secondary_status,
        ) = await self.mtcs.get_m1m3_bump_test_status(actuator_id=actuator_id)

        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=True,
            testSecondary=False,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.PASSED
        assert secondary_status is None

    async def test_run_m1m3_actuator_bump_test_primary_secondary(self) -> None:
        actuator_id = self.mtcs.get_m1m3_actuator_secondary_ids()[0]

        await self.mtcs.run_m1m3_actuator_bump_test(
            actuator_id=actuator_id,
            primary=True,
            secondary=True,
        )
        (
            primary_status,
            secondary_status,
        ) = await self.mtcs.get_m1m3_bump_test_status(actuator_id=actuator_id)

        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=True,
            testSecondary=True,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.PASSED
        assert secondary_status == MTM1M3.BumpTest.PASSED

    async def test_run_m1m3_actuator_bump_test_secondary(self) -> None:
        actuator_id = self.mtcs.get_m1m3_actuator_secondary_ids()[0]

        await self.mtcs.run_m1m3_actuator_bump_test(
            actuator_id=actuator_id,
            primary=False,
            secondary=True,
        )
        (
            primary_status,
            secondary_status,
        ) = await self.mtcs.get_m1m3_bump_test_status(actuator_id=actuator_id)

        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=False,
            testSecondary=True,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.NOTTESTED
        assert secondary_status == MTM1M3.BumpTest.PASSED

    async def test_run_m1m3_actuator_bump_test_fail(self) -> None:
        # Get a SAA actuator
        actuator_id = self.mtcs.get_m1m3_actuator_secondary_ids()[0]

        self.desired_bump_test_final_status = (
            MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT
        )

        # Run the test and expect a RuntimeError
        with pytest.raises(RuntimeError):
            await self.mtcs.run_m1m3_actuator_bump_test(
                actuator_id=actuator_id,
            )

        # Retrieve the bump test status
        primary_status, secondary_status = await self.mtcs.get_m1m3_bump_test_status(
            actuator_id=actuator_id
        )

        # Verify the mocked calls and assert the statuses
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=True,
            testSecondary=False,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT
        assert secondary_status == MTM1M3.BumpTest.NOTTESTED

    async def test_run_m1m3_actuator_bump_test_2nd_fail(self) -> None:
        # Get a DAA actuator
        actuator_id = 218

        self.desired_bump_test_final_status = (
            MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT
        )

        # Run the test and expect a RuntimeError
        with pytest.raises(RuntimeError):
            await self.mtcs.run_m1m3_actuator_bump_test(
                actuator_id=actuator_id,
                primary=False,
                secondary=True,
            )

        # Retrieve the bump test status
        primary_status, secondary_status = await self.mtcs.get_m1m3_bump_test_status(
            actuator_id=actuator_id
        )

        # Verify the mocked calls and assert the statuses
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=False,
            testSecondary=True,
            timeout=self.mtcs.long_timeout,
        )
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.NOTTESTED
        assert secondary_status == MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT

    async def test_run_m1m3_actuator_bump_test_both_fail(self) -> None:
        # Get a DAA actuator
        actuator_id = self.mtcs.get_m1m3_actuator_secondary_ids()[1]

        self.desired_bump_test_final_status = (
            MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT
        )

        # Run the test and expect a RuntimeError
        with pytest.raises(RuntimeError):
            await self.mtcs.run_m1m3_actuator_bump_test(
                actuator_id=actuator_id,
                primary=True,
                secondary=True,
            )

        # Retrieve the bump test status
        primary_status, secondary_status = await self.mtcs.get_m1m3_bump_test_status(
            actuator_id=actuator_id
        )

        # Verify the mocked calls and assert the statuses
        self.mtcs.rem.mtm1m3.evt_forceActuatorBumpTestStatus.flush.assert_called()
        self.mtcs.rem.mtm1m3.cmd_forceActuatorBumpTest.set_start.assert_awaited_with(
            actuatorId=actuator_id,
            testPrimary=True,
            testSecondary=True,
            timeout=self.mtcs.long_timeout,
        )

        assert primary_status == MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT
        assert secondary_status == MTM1M3.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT

    async def test_stop_m1m3_bump_test_running(self) -> None:
        await self.mtcs.stop_m1m3_bump_test()

        self.mtcs.rem.mtm1m3.cmd_killForceActuatorBumpTest.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_run_m1m3_actuator_bump_bad_secondary_index(self) -> None:
        primary_index = self.mtcs.get_m1m3_actuator_ids()
        secondary_index = self.mtcs.get_m1m3_actuator_secondary_ids()
        test_index = [index for index in primary_index if index not in secondary_index]

        for index in test_index:
            with pytest.raises(RuntimeError) as exception_info:
                await self.mtcs.run_m1m3_actuator_bump_test(
                    actuator_id=index,
                    primary=False,
                    secondary=True,
                )
            assert f"Actuator {index} does not have secondary axis." in str(
                exception_info.value
            )

    def test_get_m1m3_actuator_index(self) -> None:
        m1m3_actuator_ids = self.mtcs.get_m1m3_actuator_ids()
        n_actuators = len(m1m3_actuator_ids)
        for id in m1m3_actuator_ids:
            index = self.mtcs.get_m1m3_actuator_index(id)
            assert 0 <= index <= n_actuators

    def test_get_m1m3_actuator_index_invalid_id(self) -> None:
        with pytest.raises(RuntimeError):
            self.mtcs.get_m1m3_actuator_index(0)

        with pytest.raises(RuntimeError):
            self.mtcs.get_m1m3_actuator_index(1000)

    async def test_enable_m2_balance_system(self) -> None:
        await self.mtcs.enable_m2_balance_system()

        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.aget.assert_awaited_once_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.flush.assert_called()
        self.mtcs.rem.mtm2.cmd_switchForceBalanceSystem.set_start.assert_awaited_with(
            status=True, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.long_timeout
        )

    async def test_disable_m2_balance_system(self) -> None:
        self._mtm2_evt_force_balance_system_status.status = True

        await self.mtcs.disable_m2_balance_system()

        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.aget.assert_awaited_once_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.flush.assert_called()
        self.mtcs.rem.mtm2.cmd_switchForceBalanceSystem.set_start.assert_awaited_with(
            status=False, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.long_timeout
        )

    async def test_enable_m2_balance_system_when_on(self) -> None:
        self._mtm2_evt_force_balance_system_status.status = True

        await self.mtcs.enable_m2_balance_system()

        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.aget.assert_awaited_once_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.flush.assert_called()
        self.mtcs.rem.mtm2.cmd_switchForceBalanceSystem.set_start.assert_not_awaited()
        self.mtcs.rem.mtm2.evt_forceBalanceSystemStatus.next.assert_not_awaited()

    async def test_reset_m2_forces(self) -> None:
        await self.mtcs.reset_m2_forces()

        self.mtcs.rem.mtm2.cmd_resetForceOffsets.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

    async def test_run_m2_actuator_bump_test_default(self) -> None:
        actuator = 55
        period = 60
        force = 10

        # Set up mock for evt_actuatorBumpTestStatus
        self.mtcs.rem.mtm2.evt_actuatorBumpTestStatus.next = unittest.mock.AsyncMock(
            return_value=unittest.mock.Mock(actuator=55, status=MTM2.BumpTest.PASSED)
        )

        await self.mtcs.run_m2_actuator_bump_test(
            actuator=actuator,
            period=period,
            force=force,
        )

        self.mtcs.rem.mtm2.cmd_actuatorBumpTest.set_start.assert_awaited_with(
            actuator=actuator,
            period=period,
            force=force,
        )

    async def test_run_m2_actuator_bump_test_failure(self) -> None:
        actuator = 55
        period = 60
        force = 10

        # Determine if the environment uses old or new XML
        if hasattr(MTM2.BumpTest, "FAILED"):
            # Old XML version
            failed_state = MTM2.BumpTest.FAILED
        else:
            # New XML version
            failed_state = MTM2.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT

        # Set up mock for evt_actuatorBumpTestStatus
        self.mtcs.rem.mtm2.evt_actuatorBumpTestStatus.next = unittest.mock.AsyncMock(
            side_effect=[
                unittest.mock.Mock(actuator=55, status=MTM2.BumpTest.TESTINGPOSITIVE),
                unittest.mock.Mock(actuator=55, status=failed_state),
            ]
        )

        with pytest.raises(RuntimeError):
            await self.mtcs.run_m2_actuator_bump_test(
                actuator=actuator,
                period=period,
                force=force,
            )

        self.mtcs.rem.mtm2.cmd_actuatorBumpTest.set_start.assert_awaited_with(
            actuator=actuator,
            period=period,
            force=force,
        )

    async def test_run_m2_actuator_bump_test_no_status(self) -> None:
        actuator = 55
        period = 60
        force = 10

        # Determine if the environment uses old or new XML
        if hasattr(MTM2.BumpTest, "FAILED"):
            # Old XML version
            failed_state = MTM2.BumpTest.FAILED
        else:
            # New XML version
            failed_state = MTM2.BumpTest.FAILED_TESTEDPOSITIVE_OVERSHOOT

        # Set up mock for evt_actuatorBumpTestStatus
        self.mtcs.rem.mtm2.evt_actuatorBumpTestStatus.next = unittest.mock.AsyncMock(
            return_value=unittest.mock.Mock(actuator=99, status=failed_state)
        )

        with pytest.raises(RuntimeError):
            await self.mtcs.run_m2_actuator_bump_test(
                actuator=actuator,
                period=period,
                force=force,
            )

        self.mtcs.rem.mtm2.cmd_actuatorBumpTest.set_start.assert_awaited_with(
            actuator=actuator,
            period=period,
            force=force,
        )

    async def test_run_m2_actuator_bump_test_hardpoint(self) -> None:
        actuator = 5
        period = 60
        force = 10

        with pytest.raises(RuntimeError):
            await self.mtcs.run_m2_actuator_bump_test(
                actuator=actuator,
                period=period,
                force=force,
            )

    async def test_get_m2_hardpoints(self) -> None:
        hardpoints = await self.mtcs.get_m2_hardpoints()
        assert hardpoints == self._mtm2_evt_hardpointList.actuators

    async def test_stop_m2_actuator_bump(self) -> None:
        with pytest.raises(NotImplementedError):
            await self.mtcs.stop_m2_bump_test()

    async def test_enable_compensation_mode_for_hexapod_1(self) -> None:
        self._mthexapod_1_evt_compensation_mode.enabled = False

        await self.mtcs.enable_compensation_mode(component="mthexapod_1")

        assert self._mthexapod_1_evt_compensation_mode.enabled
        self.mtcs.rem.mthexapod_1.cmd_setCompensationMode.set_start.assert_awaited_with(
            enable=1, timeout=self.mtcs.long_timeout
        )

    async def test_enable_compensation_mode_for_hexapod_2(self) -> None:
        self._mthexapod_2_evt_compensation_mode.enabled = False

        await self.mtcs.enable_compensation_mode(component="mthexapod_2")

        assert self._mthexapod_2_evt_compensation_mode.enabled
        self.mtcs.rem.mthexapod_2.cmd_setCompensationMode.set_start.assert_awaited_with(
            enable=1, timeout=self.mtcs.long_timeout
        )

    async def test_enable_compensation_mode_when_enabled(self) -> None:
        self._mthexapod_1_evt_compensation_mode.enabled = True

        await self.mtcs.enable_compensation_mode(component="mthexapod_1")

        self.mtcs.rem.mthexapod_1.cmd_setCompensationMode.set_start.assert_not_awaited()

    async def test_enable_compensation_mode_bad_component(self) -> None:
        with pytest.raises(AssertionError):
            await self.mtcs.enable_compensation_mode(component="mtm1m3")

    async def test_disable_compensation_mode_for_hexapod_1(self) -> None:
        self._mthexapod_1_evt_compensation_mode.enabled = True

        await self.mtcs.disable_compensation_mode(component="mthexapod_1")

        assert not self._mthexapod_1_evt_compensation_mode.enabled
        self.mtcs.rem.mthexapod_1.cmd_setCompensationMode.set_start.assert_awaited_with(
            enable=0, timeout=self.mtcs.long_timeout
        )

    async def test_disable_compensation_mode_when_disabled(self) -> None:
        self._mthexapod_1_evt_compensation_mode.enabled = False

        await self.mtcs.disable_compensation_mode(component="mthexapod_1")

        self.mtcs.rem.mthexapod_1.cmd_setCompensationMode.set_start.assert_not_awaited()

    async def test_disable_compensation_mode_bad_component(self) -> None:
        with pytest.raises(AssertionError):
            await self.mtcs.enable_compensation_mode(component="mtm1m3")

    async def test_move_rotator(self) -> None:
        position = 10.0

        await self.mtcs.move_rotator(position=position)

        self.mtcs.rem.mtrotator.cmd_move.set_start.assert_awaited_with(
            position=position, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtrotator.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mtrotator.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.long_long_timeout, flush=False
        )

    async def test_stop_rotator(self) -> None:
        await self.mtcs.stop_rotator()

        self.mtcs.rem.mtrotator.evt_controllerState.flush.assert_called()

        self.mtcs.rem.mtrotator.cmd_stop.start.assert_awaited_with(
            timeout=self.mtcs.long_timeout
        )

        self.mtcs.rem.mtrotator.evt_controllerState.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )

        self.mtcs.rem.mtrotator.evt_controllerState.next.assert_awaited_with(
            flush=False, timeout=self.mtcs.long_timeout
        )

        assert (
            self._mtrotator_evt_controller_state.enabledSubstate
            == xml.enums.MTRotator.EnabledSubstate.STATIONARY
        )

    async def test_move_rotator_without_wait(self) -> None:
        position = 10.0

        await self.mtcs.move_rotator(position=position, wait_for_in_position=False)

        self.mtcs.rem.mtrotator.cmd_move.set_start.assert_awaited_with(
            position=position, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtrotator.evt_inPosition.aget.assert_not_awaited()
        self.mtcs.rem.mtrotator.evt_inPosition.next.assert_not_awaited()

    async def test_move_rotator_with_ccw_following_disabled_and_check_mtmount_enabled(
        self,
    ) -> None:
        position = 10.0

        self._mtmount_evt_cameraCableWrapFollowing.enabled = 0
        self.mtcs.check.mtmount = True

        with pytest.raises(
            RuntimeError,
            match="Trying to move rotator while camera cable wrap following is disabled.",
        ):
            await self.mtcs.move_rotator(position=position)

        self.mtcs.rem.mtrotator.cmd_move.set_start.assert_not_awaited()

    async def test_move_rotator_with_ccw_following_and_check_mtmount_disabled(
        self,
    ) -> None:
        position = 10.0

        self._mtmount_evt_cameraCableWrapFollowing.enabled = 0
        self.mtcs.check.mtmount = False

        await self.mtcs.move_rotator(position=position)

        self.mtcs.rem.mtrotator.cmd_move.set_start.assert_awaited_with(
            position=position, timeout=self.mtcs.long_timeout
        )
        self.mtcs.rem.mtrotator.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mtrotator.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mtrotator.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.long_long_timeout, flush=False
        )

    async def test_move_camera_hexapod(self) -> None:
        hexapod_positions = dict([(axis, np.random.rand()) for axis in "xyzuv"])

        await self.mtcs.move_camera_hexapod(**hexapod_positions)

        for axis in hexapod_positions:
            assert (
                getattr(self._mthexapod_1_evt_uncompensated_position, axis)
                == hexapod_positions[axis]
            )

        self.mtcs.rem.mthexapod_1.cmd_moveInSteps.set_start.assert_awaited_with(
            **hexapod_positions,
            w=0.0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.hexapod_movement_timeout,
        )

        assert self._mthexapod_1_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_1.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_1.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mthexapod_1.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.hexapod_movement_timeout, flush=False
        )

    async def test_move_m2_hexapod(self) -> None:
        hexapod_positions = dict([(axis, np.random.rand()) for axis in "xyzuv"])

        await self.mtcs.move_m2_hexapod(**hexapod_positions)

        for axis in hexapod_positions:
            assert (
                getattr(self._mthexapod_2_evt_uncompensated_position, axis)
                == hexapod_positions[axis]
            )

        self.mtcs.rem.mthexapod_2.cmd_moveInSteps.set_start.assert_awaited_with(
            **hexapod_positions,
            w=0.0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.hexapod_movement_timeout,
        )

        assert self._mthexapod_2_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_2.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_2.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mthexapod_2.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.hexapod_movement_timeout, flush=False
        )

    async def test_offset_camera_hexapod(self) -> None:
        hexapod_positions = dict([(axis, np.random.rand()) for axis in "xyzuv"])

        await self.mtcs.offset_camera_hexapod(**hexapod_positions)

        for axis in hexapod_positions:
            assert (
                getattr(self._mthexapod_1_evt_uncompensated_position, axis)
                == hexapod_positions[axis]
            )

        self.mtcs.rem.mthexapod_1.cmd_moveInSteps.set_start.assert_awaited_with(
            **hexapod_positions,
            w=0.0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.long_timeout,
        )

        assert self._mthexapod_1_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_1.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_1.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mthexapod_1.evt_inPosition.next.assert_awaited()

    async def test_offset_m2_hexapod(self) -> None:
        hexapod_positions = dict([(axis, np.random.rand()) for axis in "xyzuv"])

        await self.mtcs.offset_m2_hexapod(**hexapod_positions)

        for axis in hexapod_positions:
            assert (
                getattr(self._mthexapod_2_evt_uncompensated_position, axis)
                == hexapod_positions[axis]
            )

        self.mtcs.rem.mthexapod_2.cmd_moveInSteps.set_start.assert_awaited_with(
            **hexapod_positions,
            w=0.0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.long_timeout,
        )

        assert self._mthexapod_2_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_2.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_2.evt_inPosition.flush.assert_called()

        self.mtcs.rem.mthexapod_2.evt_inPosition.next.assert_awaited()

    async def test_reset_camera_hexapod_position(self) -> None:
        self._mthexapod_1_evt_uncompensated_position.z = 10.0

        await self.mtcs.reset_camera_hexapod_position()

        for axis in "xyzuvw":
            assert getattr(self._mthexapod_1_evt_uncompensated_position, axis) == 0.0

        assert self._mthexapod_1_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_1.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_1.evt_inPosition.flush.assert_called()
        self.mtcs.rem.mthexapod_1.cmd_moveInSteps.set_start.assert_awaited_with(
            x=0,
            y=0,
            z=0,
            u=0,
            v=0,
            w=0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.hexapod_movement_timeout,
        )
        self.mtcs.rem.mthexapod_1.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.hexapod_movement_timeout, flush=False
        )

    async def test_reset_m2_hexapod_position(self) -> None:
        self._mthexapod_2_evt_uncompensated_position.z = 10.0

        await self.mtcs.reset_m2_hexapod_position()

        for axis in "xyzuvw":
            assert getattr(self._mthexapod_2_evt_uncompensated_position, axis) == 0.0

        assert self._mthexapod_2_evt_in_position.inPosition

        self.mtcs.rem.mthexapod_2.evt_inPosition.aget.assert_awaited_with(
            timeout=self.mtcs.fast_timeout
        )
        self.mtcs.rem.mthexapod_2.evt_inPosition.flush.assert_called()
        self.mtcs.rem.mthexapod_2.cmd_moveInSteps.set_start.assert_awaited_with(
            x=0,
            y=0,
            z=0,
            u=0,
            v=0,
            w=0,
            overwriteStepSizeFromConfig=True,
            sync=True,
            timeout=self.mtcs.hexapod_movement_timeout,
        )
        self.mtcs.rem.mthexapod_2.evt_inPosition.next.assert_awaited_with(
            timeout=self.mtcs.hexapod_movement_timeout, flush=False
        )

    async def test_move_p2p_azel(self) -> None:
        await self.mtcs.enable()

        await self.mtcs.move_p2p_azel(az=0.0, el=80.0)

        self.mtcs.rem.mtmount.cmd_moveToTarget.set_start.assert_awaited_with(
            azimuth=0.0,
            elevation=80.0,
            timeout=120.0,
        )

        self.assert_m1m3_booster_valve()

    async def test_move_p2p_azel_with_timeout(self) -> None:
        await self.mtcs.enable()

        await self.mtcs.move_p2p_azel(az=0.0, el=80.0, timeout=30.0)

        self.mtcs.rem.mtmount.cmd_moveToTarget.set_start.assert_awaited_with(
            azimuth=0.0,
            elevation=80.0,
            timeout=30.0,
        )

        self.assert_m1m3_booster_valve()

    async def test_move_p2p_azel_fail_cscs_not_enabled(self) -> None:
        with pytest.raises(
            RuntimeError,
            match=".* state is <State.STANDBY: 5>, expected <State.ENABLED: 2>",
        ):
            await self.mtcs.move_p2p_azel(az=0.0, el=80.0, timeout=30.0)

    async def test_move_p2p_radec(self) -> None:
        az = 90.0
        el = 80.0

        radec = self.mtcs.radec_from_azel(az=az, el=el)

        await self.mtcs.enable()

        self.log.info(f"{radec=}")
        await self.mtcs.move_p2p_radec(
            ra=radec.ra.to(units.hourangle).value,
            dec=radec.dec.value,
        )

        self.mtcs.rem.mtmount.cmd_moveToTarget.set_start.assert_awaited_with(
            azimuth=pytest.approx(az, abs=1e-1),
            elevation=pytest.approx(el, abs=1e-1),
            timeout=120.0,
        )

        self.assert_m1m3_booster_valve()

    async def test_move_p2p_radec_fail_cscs_not_enabled(self) -> None:
        az = 90.0
        el = 80.0

        radec = self.mtcs.radec_from_azel(az=az, el=el)

        with pytest.raises(
            RuntimeError,
            match=".* state is <State.STANDBY: 5>, expected <State.ENABLED: 2>",
        ):
            await self.mtcs.move_p2p_radec(
                ra=radec.ra.to(units.hourangle).value,
                dec=radec.dec.value,
            )

    async def test_m1m3_booster_valve(self) -> None:
        async with self.mtcs.m1m3_booster_valve():
            await asyncio.sleep(0)

        self.assert_m1m3_booster_valve()

    async def test_m1m3_booster_valve_no_m1m3(self) -> None:
        self.mtcs.check.mtm1m3 = False

        async with self.mtcs.m1m3_booster_valve():
            await asyncio.sleep(0)

        self.assert_m1m3_booster_valve_no_m1m3()

    async def test_m1m3_booster_valve_opened(self) -> None:
        self._mtm1m3_evt_force_actuator_state.slewFlag = True

        async with self.mtcs.m1m3_booster_valve():
            await asyncio.sleep(0)

        self.assert_m1m3_booster_valve_opened()

    async def test_m1m3_booster_valve_failure(self) -> None:
        with pytest.raises(RuntimeError):
            async with self.mtcs.m1m3_booster_valve():
                raise RuntimeError("Testing booster valve context with failure.")
        self.assert_m1m3_booster_valve(cleared=False)

    def assert_m1m3_booster_valve(self, cleared: bool = True) -> None:
        # M1M3 booster valve, xml 16/17/19 compatibility
        if hasattr(self.mtcs.rem.mtm1m3, "cmd_setAirSlewFlag"):
            self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_awaited_with(
                flush=False, timeout=self.mtcs.long_timeout
            )
            mtm1m3_cmd_set_air_slew_flags_calls = [
                unittest.mock.call(slewFlag=True, timeout=self.mtcs.fast_timeout),
                unittest.mock.call(slewFlag=False, timeout=self.mtcs.fast_timeout),
            ]
            self.mtcs.rem.mtm1m3.cmd_setAirSlewFlag.set_start.assert_has_awaits(
                mtm1m3_cmd_set_air_slew_flags_calls
            )
        elif hasattr(self.mtcs.rem.mtm1m3, "cmd_setSlewFlag"):
            self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            mtm1m3_evt_force_controller_state_next_calls = [
                unittest.mock.call(flush=False, timeout=self.mtcs.long_long_timeout),
                unittest.mock.call(flush=False, timeout=self.mtcs.fast_timeout),
            ]

            self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_has_awaits(
                mtm1m3_evt_force_controller_state_next_calls
            )
            self.mtcs.rem.mtm1m3.cmd_setSlewFlag.start.assert_awaited_with(
                timeout=self.mtcs.long_timeout,
            )
            if cleared:
                self.mtcs.rem.mtm1m3.cmd_clearSlewFlag.start.assert_awaited_with(
                    timeout=self.mtcs.long_timeout,
                )
            else:
                self.mtcs.rem.mtm1m3.cmd_clearSlewFlag.start.assert_not_awaited()

        else:
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.next.assert_awaited_with(
                flush=False, timeout=self.mtcs.long_timeout
            )
            self.mtcs.rem.mtm1m3.cmd_boosterValveOpen.start.assert_awaited_with(
                timeout=self.mtcs.fast_timeout,
            )
            self.mtcs.rem.mtm1m3.cmd_boosterValveClose.start.assert_awaited_with(
                timeout=self.mtcs.fast_timeout,
            )

    def assert_m1m3_booster_valve_opened(self) -> None:
        # M1M3 booster valve, xml 16/17/19 compatibility
        if hasattr(self.mtcs.rem.mtm1m3, "cmd_setAirSlewFlag"):
            self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_awaited_with(
                flush=False, timeout=self.mtcs.long_timeout
            )
            mtm1m3_cmd_set_air_slew_flags_calls = [
                unittest.mock.call(slewFlag=False, timeout=self.mtcs.fast_timeout),
            ]
            self.mtcs.rem.mtm1m3.cmd_setAirSlewFlag.set_start.assert_awaited_once()
            self.mtcs.rem.mtm1m3.cmd_setAirSlewFlag.set_start.assert_has_awaits(
                mtm1m3_cmd_set_air_slew_flags_calls
            )
        elif hasattr(self.mtcs.rem.mtm1m3, "cmd_setSlewFlag"):
            self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            mtm1m3_evt_force_controller_state_next_calls = [
                unittest.mock.call(flush=False, timeout=self.mtcs.long_long_timeout),
                unittest.mock.call(flush=False, timeout=self.mtcs.fast_timeout),
            ]
            self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_has_awaits(
                mtm1m3_evt_force_controller_state_next_calls
            )
            self.mtcs.rem.mtm1m3.cmd_setSlewFlag.start.assert_not_awaited()
            self.mtcs.rem.mtm1m3.cmd_clearSlewFlag.start.assert_awaited_with(
                timeout=self.mtcs.long_timeout
            )
        else:
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.flush.assert_called()
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.aget.assert_awaited_with(
                timeout=self.mtcs.fast_timeout
            )
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.next.assert_awaited_with(
                flush=False, timeout=self.mtcs.long_timeout
            )
            self.mtcs.rem.mtm1m3.cmd_boosterValveOpen.start.assert_not_awaited()
            self.mtcs.rem.mtm1m3.cmd_boosterValveClose.start.assert_awaited_with(
                timeout=self.mtcs.fast_timeout,
            )

    def assert_m1m3_booster_valve_no_m1m3(self) -> None:
        if hasattr(self.mtcs.rem.mtm1m3, "cmd_setAirSlewFlag"):
            self.mtcs.rem.mtm1m3.evt_forceControllerState.flush.assert_not_called()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.aget.assert_not_awaited()
            self.mtcs.rem.mtm1m3.evt_forceControllerState.next.assert_not_awaited()
            self.mtcs.rem.mtm1m3.cmd_setAirSlewFlag.set_start.assert_not_awaited()
        else:
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.flush.assert_not_called()
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.aget.assert_not_awaited()
            self.mtcs.rem.mtm1m3.evt_boosterValveStatus.next.assert_not_awaited()
            self.mtcs.rem.mtm1m3.cmd_boosterValveOpen.start.assert_not_awaited()
            self.mtcs.rem.mtm1m3.cmd_boosterValveClose.start.assert_not_awaited()

    def assert_compensation_mode(self) -> None:
        for component in self.mtcs.compensation_mode_components:
            if getattr(self.mtcs.check, component):
                assert getattr(self, f"_{component}_evt_compensation_mode").enabled
                remote = getattr(self.mtcs.rem, component)
                remote.cmd_setCompensationMode.set_start.assert_awaited_with(
                    enable=1, timeout=self.mtcs.long_timeout
                )

    async def test_set_m1m3_slew_controller_settings_changes_setting(self) -> None:
        # Test changing a setting
        await self.run_set_m1m3_slew_controller_setting_test(
            initial_setting_value=False,
            desired_setting=MTM1M3.SetSlewControllerSettings.ACCELERATIONFORCES,
            desired_value=True,
        )

    async def test_set_m1m3_slew_controller_settings_no_change_for_same_setting(
        self,
    ) -> None:
        # Test no change for the same setting
        await self.run_set_m1m3_slew_controller_setting_test(
            initial_setting_value=True,
            desired_setting=MTM1M3.SetSlewControllerSettings.ACCELERATIONFORCES,
            desired_value=True,
        )

    async def run_set_m1m3_slew_controller_setting_test(
        self,
        initial_setting_value: bool,
        desired_setting: MTM1M3.SetSlewControllerSettings,
        desired_value: bool,
    ) -> None:
        # Set initial state directly in the mock
        setting_key = desired_setting.name
        setattr(
            self.mtcs.rem.mtm1m3.evt_slewControllerSettings,
            setting_key,
            initial_setting_value,
        )

        # Call the method to set the new setting
        await self.mtcs.set_m1m3_slew_controller_settings(
            desired_setting, desired_value
        )

        # Prepare expected settings for assertion
        expected_settings = {setting_key: desired_value}

        # Assert that the settings have been correctly applied
        await self.assert_m1m3_slew_settings_applied(expected_settings)

    async def test_set_m1m3_slew_controller_settings_with_invalid_setting(self) -> None:
        # Invalid enum
        invalid_setting = 999

        # Test that a ValueError is raised for the invalid setting
        with self.assertRaises(ValueError):
            await self.mtcs.set_m1m3_slew_controller_settings(invalid_setting, True)

        # Test that the underlying command is not called
        self.mtcs.rem.mtm1m3.cmd_setSlewControllerSettings.set_start.assert_not_called()

    async def assert_m1m3_slew_settings_applied(
        self, expected_settings: typing.Dict[str, bool]
    ) -> None:
        # Retrieve the actual settings
        actual_settings = await self.mtcs.get_m1m3_slew_controller_settings()

        # Compare actual and expected settings
        for setting, expected_value in expected_settings.items():
            assert (
                actual_settings[setting] == expected_value
            ), f"Setting {setting} expected to be {expected_value} but was {actual_settings[setting]}"

    async def test_assert_m1m3_force_balance_system_enabled_passes(self) -> None:
        """Test that assertion passes when force balance is enabled."""
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = True
        await self.mtcs.assert_m1m3_force_balance_system_enabled()

    async def test_assert_m1m3_force_balance_system_enabled_fails(self) -> None:
        """Test that assertion raises when force balance is not enabled."""
        self._mtm1m3_evt_force_actuator_state.balanceForcesApplied = False
        with self.assertRaises(RuntimeError) as context:
            await self.mtcs.assert_m1m3_force_balance_system_enabled()
        assert "M1M3 force balance system is not enabled" in str(context.exception)

    async def test_m1m3_in_engineering_mode(self) -> None:
        async with self.mtcs.m1m3_in_engineering_mode():
            await asyncio.sleep(0)

        self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_awaited_once()
        self.mtcs.rem.mtm1m3.cmd_exitEngineering.start.assert_awaited_once()

    async def test_m1m3_in_engineering_mode_with_failed_op(self) -> None:
        try:
            async with self.mtcs.m1m3_in_engineering_mode():
                raise RuntimeError("This is a test.")
        except RuntimeError:
            pass

        self.mtcs.rem.mtm1m3.cmd_enterEngineering.start.assert_awaited_once()
        self.mtcs.rem.mtm1m3.cmd_exitEngineering.start.assert_awaited_once()

    async def test_disable_aos_closed_loop(self) -> None:
        await self.mtcs.disable_aos_closed_loop()
        self.mtcs.rem.mtaos.cmd_stopClosedLoop.start.assert_awaited_once()

    async def test_enable_aos_closed_loop(self) -> None:
        config = {
            "truncation_index": 5,
            "comp_dof_idx": {
                "m2HexPos": [0, 1, 2, 3, 4],
            },
        }

        await self.mtcs.enable_aos_closed_loop(config)
        self.mtcs.rem.mtaos.cmd_startClosedLoop.set_start.assert_awaited_once_with(
            config=config, timeout=self.mtcs.aos_closed_loop_timeout
        )

    def _set_closed_loop_state(self, state: xml.enums.MTAOS.ClosedLoopState) -> None:
        self._mtaos_evt_closed_loop_state.state = state

    def _set_closed_loop_next_state(
        self, *states: xml.enums.MTAOS.ClosedLoopState | None
    ) -> None:
        """Make successive closedLoopState events report ``states``, timing
        out if a state is `None` or once all states were reported.
        """
        remaining_states = iter(states)

        async def next_state(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            state = next(remaining_states, None)
            if state is None:
                raise asyncio.TimeoutError()
            return types.SimpleNamespace(state=state)

        self.mtcs.rem.mtaos.evt_closedLoopState.next.side_effect = next_state

    async def test_handle_aos_close_loop_idle(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.IDLE)

        assert not await self.mtcs.handle_aos_close_loop(wait=True)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_waiting_apply(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        with unittest.mock.patch.object(
            self.mtcs, "wait_for_mtmount_inposition", unittest.mock.AsyncMock()
        ) as wait_for_mtmount_inposition:
            assert await self.mtcs.handle_aos_close_loop()

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        wait_for_mtmount_inposition.assert_not_awaited()

    async def test_handle_aos_close_loop_processing_no_wait(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.PROCESSING)
        self._set_closed_loop_next_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        assert not await self.mtcs.handle_aos_close_loop(wait=False)

        self.mtcs.rem.mtaos.evt_closedLoopState.next.assert_not_awaited()
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_processing_wait(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.PROCESSING)
        self._set_closed_loop_next_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        assert await self.mtcs.handle_aos_close_loop(wait=True)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()

    async def test_handle_aos_close_loop_processing_timeout(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.PROCESSING)
        self._set_closed_loop_next_state(None)

        assert not await self.mtcs.handle_aos_close_loop(wait=True)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_processing_to_error(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.PROCESSING)
        self._set_closed_loop_next_state(xml.enums.MTAOS.ClosedLoopState.ERROR)

        assert not await self.mtcs.handle_aos_close_loop(wait=True)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_waiting_image_wait(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_IMAGE)
        self._set_closed_loop_next_state(
            xml.enums.MTAOS.ClosedLoopState.PROCESSING,
            xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY,
        )

        assert await self.mtcs.handle_aos_close_loop(wait=True)

        assert self.mtcs.rem.mtaos.evt_closedLoopState.next.await_count == 2
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()

    async def test_handle_aos_close_loop_waiting_image_no_wait(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_IMAGE)
        self._set_closed_loop_next_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        assert not await self.mtcs.handle_aos_close_loop(wait=False)

        self.mtcs.rem.mtaos.evt_closedLoopState.next.assert_not_awaited()
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_waiting_image_timeout(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_IMAGE)
        self._set_closed_loop_next_state(None)

        assert not await self.mtcs.handle_aos_close_loop(wait=True)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_target_not_finite(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        self._mtmount_evt_target.elevation = float("nan")

        assert not await self.mtcs.handle_aos_close_loop()

        self.mtcs.rem.mtmount.evt_target.next.assert_awaited_once()
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_target_timeout(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        self.mtcs.rem.mtmount.evt_target.next.side_effect = asyncio.TimeoutError

        assert not await self.mtcs.handle_aos_close_loop()

        self.mtcs.rem.mtmount.evt_target.next.assert_awaited_once()
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_mount_in_position_while_waiting_for_target(
        self,
    ) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        mount_in_position: asyncio.Future[float] = (
            asyncio.get_running_loop().create_future()
        )

        async def next_target(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            # Mount gets in position while waiting for the target event.
            mount_in_position.set_result(time.monotonic())
            return self._mtmount_evt_target

        self.mtcs.rem.mtmount.evt_target.next.side_effect = next_target

        assert not await self.mtcs.handle_aos_close_loop(
            wait=True, in_position={"mtmount": mount_in_position}
        )

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_mount_already_in_position(self) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        mount_in_position: asyncio.Future[float] = (
            asyncio.get_running_loop().create_future()
        )
        mount_in_position.set_result(time.monotonic())

        assert not await self.mtcs.handle_aos_close_loop(
            wait=True, in_position={"mtmount": mount_in_position}
        )

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    async def test_handle_aos_close_loop_mount_in_position_during_correction(
        self,
    ) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        mount_in_position: asyncio.Future[float] = (
            asyncio.get_running_loop().create_future()
        )

        async def issue_correction(*args: typing.Any, **kwargs: typing.Any) -> None:
            # Mount gets in position while the correction is being applied.
            mount_in_position.set_result(time.monotonic())
            await asyncio.sleep(0.1)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.side_effect = issue_correction

        with unittest.mock.patch.object(
            self.mtcs, "wait_for_mtmount_inposition", unittest.mock.AsyncMock()
        ) as wait_for_mtmount_inposition:
            assert await self.mtcs.handle_aos_close_loop(
                wait=True, in_position={"mtmount": mount_in_position}
            )

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        wait_for_mtmount_inposition.assert_awaited_once()

    async def test_handle_aos_close_loop_correction_before_mount_in_position(
        self,
    ) -> None:
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        mount_in_position: asyncio.Future[float] = (
            asyncio.get_running_loop().create_future()
        )

        with unittest.mock.patch.object(
            self.mtcs, "wait_for_mtmount_inposition", unittest.mock.AsyncMock()
        ) as wait_for_mtmount_inposition:
            assert await self.mtcs.handle_aos_close_loop(
                wait=True, in_position={"mtmount": mount_in_position}
            )

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        wait_for_mtmount_inposition.assert_not_awaited()

    def _delay_mount_in_position(
        self, delay: float
    ) -> "unittest.mock._patch[unittest.mock.AsyncMock]":
        """Patch `wait_for_mtmount_inposition` so the mount takes ``delay``
        seconds to get in position, giving the concurrent AOS task time to
        issue the correction during the slew (the mock mount is otherwise in
        position immediately).
        """
        original = self.mtcs.wait_for_mtmount_inposition

        async def delayed(*args: typing.Any, **kwargs: typing.Any) -> None:
            await asyncio.sleep(delay)
            await original(*args, **kwargs)

        return unittest.mock.patch.object(
            self.mtcs,
            "wait_for_mtmount_inposition",
            unittest.mock.AsyncMock(side_effect=delayed),
        )

    async def test_slew_applies_aos_correction(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        with self._delay_mount_in_position(
            self.heartbeat_time * 3
        ) as wait_for_mtmount_inposition:
            await self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        # Correction completed before the mount was in position; no re-check.
        wait_for_mtmount_inposition.assert_awaited_once()

    async def test_slew_aos_correction_completes_after_mount_in_position(
        self,
    ) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        async def slow_correction(*args: typing.Any, **kwargs: typing.Any) -> None:
            await asyncio.sleep(self.heartbeat_time * 4)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.side_effect = slow_correction

        with self._delay_mount_in_position(
            self.heartbeat_time * 2
        ) as wait_for_mtmount_inposition:
            await self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        # Once for the slew and once more after the late correction.
        assert wait_for_mtmount_inposition.await_count == 2

    async def test_slew_aos_correction_fails(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.side_effect = RuntimeError(
            "Correction rejected."
        )

        # A failed correction must not fail the slew.
        with self._delay_mount_in_position(self.heartbeat_time * 3):
            await self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()

    async def test_slew_aos_correction_not_ready(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.PROCESSING)

        # MTAOS never finishes processing; the slew must not wait for it.
        async def never_ready(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
            await asyncio.sleep(3600.0)

        self.mtcs.rem.mtaos.evt_closedLoopState.next.side_effect = never_ready

        await asyncio.wait_for(
            self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky),
            timeout=self.mtcs.long_long_timeout,
        )

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()

    def _create_in_position_futures(
        self, *components: str
    ) -> dict[str, asyncio.Future[float]]:
        loop = asyncio.get_running_loop()
        return {component: loop.create_future() for component in components}

    async def test_wait_for_inposition_resolves_in_position(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        check = copy.copy(self.mtcs.check)
        check.mtdome = False
        components = ("mtmount", "mtrotator", "mthexapod_1", "mthexapod_2")
        in_position = self._create_in_position_futures(*components)

        start_time = time.monotonic()
        await self.mtcs.wait_for_inposition(
            timeout=self.mtcs.long_timeout,
            wait_settle=False,
            check=check,
            in_position=in_position,
        )
        end_time = time.monotonic()

        for component in components:
            assert in_position[component].done(), component
            assert start_time <= in_position[component].result() <= end_time

    async def test_wait_for_inposition_partial_in_position(self) -> None:
        """Components without a future are waited for but not recorded, and
        futures of unchecked components are left untouched.
        """
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        check = copy.copy(self.mtcs.check)
        check.mtdome = False
        check.mthexapod_2 = False
        in_position = self._create_in_position_futures("mthexapod_1", "mthexapod_2")

        await self.mtcs.wait_for_inposition(
            timeout=self.mtcs.long_timeout,
            wait_settle=False,
            check=check,
            in_position=in_position,
        )

        assert in_position["mthexapod_1"].done()
        assert not in_position["mthexapod_2"].done()

    async def test_wait_for_component_inposition_resolves_in_position(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        in_position = self._create_in_position_futures(
            "mtmount", "mtdome", "mtrotator", "mthexapod_1", "mthexapod_2"
        )

        await self.mtcs.wait_for_mtmount_inposition(
            timeout=self.mtcs.long_timeout,
            wait_settle=False,
            in_position=in_position["mtmount"],
        )
        await self.mtcs.wait_for_dome_inposition(
            timeout=self.mtcs.long_timeout, in_position=in_position["mtdome"]
        )
        await self.mtcs.wait_for_rotator_inposition(
            timeout=self.mtcs.long_timeout, in_position=in_position["mtrotator"]
        )
        for hexapod in ("mthexapod_1", "mthexapod_2"):
            await self.mtcs.wait_for_hexapod_inposition(
                hexapod,
                timeout=self.mtcs.long_timeout,
                in_position=in_position[hexapod],
            )

        assert all(future.done() for future in in_position.values())

    async def test_wait_for_inposition_does_not_overwrite_in_position(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()

        in_position = self._create_in_position_futures("mthexapod_1")
        in_position["mthexapod_1"].set_result(-1.0)

        await self.mtcs.wait_for_hexapod_inposition(
            "mthexapod_1",
            timeout=self.mtcs.long_timeout,
            in_position=in_position["mthexapod_1"],
        )

        assert in_position["mthexapod_1"].result() == -1.0

    async def _handle_aos_close_loop_recheck(
        self, in_position: dict[str, asyncio.Future[float]]
    ) -> unittest.mock.AsyncMock:
        """Run handle_aos_close_loop with a correction ready and return the
        mocked `wait_for_inposition` used for the re-check.
        """
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)
        with unittest.mock.patch.object(
            self.mtcs, "wait_for_inposition", unittest.mock.AsyncMock()
        ) as wait_for_inposition:
            assert await self.mtcs.handle_aos_close_loop(
                wait=True, in_position=in_position
            )
        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        return wait_for_inposition

    def _assert_rechecked(
        self, wait_for_inposition: unittest.mock.AsyncMock, *components: str
    ) -> None:
        wait_for_inposition.assert_awaited_once()
        assert wait_for_inposition.await_args is not None
        check = wait_for_inposition.await_args.kwargs["check"]
        for component in (
            "mtmount",
            "mtdome",
            "mtrotator",
            "mthexapod_1",
            "mthexapod_2",
        ):
            assert getattr(check, component) == (component in components), component

    async def test_handle_aos_close_loop_rechecks_hexapod_in_position_before(
        self,
    ) -> None:
        in_position = self._create_in_position_futures(
            "mtmount", "mthexapod_1", "mthexapod_2"
        )
        # Camera hexapod in position before the correction, M2 hexapod still
        # moving and mount still slewing.
        in_position["mthexapod_1"].set_result(time.monotonic())

        wait_for_inposition = await self._handle_aos_close_loop_recheck(in_position)

        self._assert_rechecked(wait_for_inposition, "mthexapod_1")

    async def test_handle_aos_close_loop_rechecks_in_position_during_correction(
        self,
    ) -> None:
        in_position = self._create_in_position_futures(
            "mtmount", "mthexapod_1", "mthexapod_2"
        )

        async def issue_correction(*args: typing.Any, **kwargs: typing.Any) -> None:
            # Everything reports in position while the correction is applied,
            # possibly before the new motion started.
            for future in in_position.values():
                future.set_result(time.monotonic())
            await asyncio.sleep(0.1)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.side_effect = issue_correction

        wait_for_inposition = await self._handle_aos_close_loop_recheck(in_position)

        self._assert_rechecked(
            wait_for_inposition, "mtmount", "mthexapod_1", "mthexapod_2"
        )

    async def test_handle_aos_close_loop_no_recheck_in_position_after(
        self,
    ) -> None:
        in_position = self._create_in_position_futures(
            "mtmount", "mthexapod_1", "mthexapod_2"
        )
        # Timestamp after the correction completes: in position already
        # accounts for the correction.
        in_position["mthexapod_2"].set_result(time.monotonic() + 3600.0)

        wait_for_inposition = await self._handle_aos_close_loop_recheck(in_position)

        wait_for_inposition.assert_not_awaited()

    async def test_handle_aos_close_loop_no_recheck_nothing_in_position(
        self,
    ) -> None:
        in_position = self._create_in_position_futures(
            "mtmount", "mthexapod_1", "mthexapod_2"
        )

        wait_for_inposition = await self._handle_aos_close_loop_recheck(in_position)

        wait_for_inposition.assert_not_awaited()

    async def test_handle_aos_close_loop_ignores_cancelled_in_position(
        self,
    ) -> None:
        in_position = self._create_in_position_futures("mthexapod_1", "mthexapod_2")
        in_position["mthexapod_1"].cancel()
        in_position["mthexapod_2"].set_result(time.monotonic())

        wait_for_inposition = await self._handle_aos_close_loop_recheck(in_position)

        self._assert_rechecked(wait_for_inposition, "mthexapod_2")

    def _count_hexapod_inposition(
        self,
    ) -> tuple["unittest.mock._patch[unittest.mock.AsyncMock]", dict[str, int]]:
        """Patch `wait_for_hexapod_inposition` to count calls per hexapod."""
        original = self.mtcs.wait_for_hexapod_inposition
        counts = {"mthexapod_1": 0, "mthexapod_2": 0}

        async def counting(
            component: str, *args: typing.Any, **kwargs: typing.Any
        ) -> str:
            counts[component] += 1
            return await original(component, *args, **kwargs)

        return (
            unittest.mock.patch.object(
                self.mtcs,
                "wait_for_hexapod_inposition",
                unittest.mock.AsyncMock(side_effect=counting),
            ),
            counts,
        )

    async def test_slew_rechecks_hexapods_after_aos_correction(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.WAITING_APPLY)

        # The mock hexapods report in position a couple of seconds into the
        # slew. Make the correction take long enough for that to happen
        # before it completes, so both hexapods must be re-checked, while the
        # mount is still slewing.
        async def slow_correction(*args: typing.Any, **kwargs: typing.Any) -> None:
            await asyncio.sleep(self.heartbeat_time * 4)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.side_effect = slow_correction

        patch_hexapods, counts = self._count_hexapod_inposition()
        with patch_hexapods, self._delay_mount_in_position(
            self.heartbeat_time * 8
        ) as wait_for_mtmount_inposition:
            await self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_awaited_once()
        assert counts == {"mthexapod_1": 2, "mthexapod_2": 2}
        # Mount was still slewing when the correction completed; no re-check.
        wait_for_mtmount_inposition.assert_awaited_once()

    async def test_slew_no_aos_correction_no_hexapod_recheck(self) -> None:
        await self.mtcs.enable()
        await self.mtcs.assert_all_enabled()
        self._set_closed_loop_state(xml.enums.MTAOS.ClosedLoopState.IDLE)

        patch_hexapods, counts = self._count_hexapod_inposition()
        with patch_hexapods:
            await self.mtcs.slew_object(name="HD 185975", rot_type=RotType.Sky)

        self.mtcs.rem.mtaos.cmd_issueCorrection.start.assert_not_awaited()
        assert counts == {"mthexapod_1": 1, "mthexapod_2": 1}

    async def test_home_both_axes_success(self) -> None:
        """Test successful homing with M1M3 raised and MTMount enabled."""
        await self.mtcs.enable()
        await self.mtcs.raise_m1m3()

        await self.mtcs.home_both_axes()

        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_awaited_once_with(
            timeout=self.mtcs.home_both_axes_timeout
        )

    async def test_home_both_axes_with_retries(self) -> None:
        """Test homing retries on failure and eventually succeeds."""
        await self.mtcs.enable()
        await self.mtcs.raise_m1m3()

        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.side_effect = [
            RuntimeError("Simulated homing failure"),
            RuntimeError("Simulated homing failure"),
            None,
        ]

        await self.mtcs.home_both_axes(homing_attempts=3)

        assert self.mtcs.rem.mtmount.cmd_homeBothAxes.start.call_count == 3

    async def test_home_both_axes_fails_after_max_attempts(self) -> None:
        """Test homing fails after exhausting all attempts."""
        await self.mtcs.enable()
        await self.mtcs.raise_m1m3()

        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.side_effect = RuntimeError(
            "Simulated homing failure"
        )

        with pytest.raises(RuntimeError) as exc_info:
            await self.mtcs.home_both_axes(homing_attempts=3)

        assert "Failed to home both axes after 3 attempts" in str(exc_info.value)
        assert self.mtcs.rem.mtmount.cmd_homeBothAxes.start.call_count == 3

    async def test_home_both_axes_m1m3_not_raised(self) -> None:
        """Test homing fails when M1M3 is not raised."""
        await self.mtcs.enable()
        # M1M3 starts in PARKED state by default (not raised)

        with pytest.raises(RuntimeError) as exc_info:
            await self.mtcs.home_both_axes()

        assert "M1M3 mirror is not raised" in str(exc_info.value)
        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_not_awaited()

    async def test_home_both_axes_mtmount_not_enabled(self) -> None:
        """Test homing fails when MTMount is not enabled."""
        await self.mtcs.enable()
        await self.mtcs.raise_m1m3()

        # Now disable MTMount
        await self.mtcs.set_state(
            salobj.State.DISABLED,
            components=["mtmount"],
        )

        with pytest.raises(RuntimeError) as exc_info:
            await self.mtcs.home_both_axes()

        assert "MTMount is not enabled" in str(exc_info.value)
        self.mtcs.rem.mtmount.cmd_homeBothAxes.start.assert_not_awaited()
