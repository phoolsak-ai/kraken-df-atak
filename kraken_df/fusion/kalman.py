"""2D Constant-Velocity Kalman Filter in local ENU coordinates for moving RF emitter tracking."""

from __future__ import annotations

from datetime import datetime, timezone
import math

import numpy as np

from kraken_df.fusion.geo import enu_to_wgs84, wgs84_to_enu, wrap_angle_360
from kraken_df.models import ErrorEllipse


class TargetKalmanFilter:
    """Tracks a single RF emitter in ENU [east, north, v_east, v_north] with adaptive covariance."""

    def __init__(
        self,
        init_lat: float,
        init_lon: float,
        init_ellipse: ErrorEllipse,
        timestamp: datetime,
        process_accel_mps2: float = 1.8,
    ) -> None:
        self.ref_lat = init_lat
        self.ref_lon = init_lon
        self.last_ts = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
        self.process_accel_mps2 = process_accel_mps2

        # State vector: [east_m, north_m, vel_east_mps, vel_north_mps]
        self.x = np.array([0.0, 0.0, 0.0, 0.0], dtype=float)

        # Initial covariance from initial fix error ellipse (95% -> ~2.45 sigma)
        pos_var = max((init_ellipse.cep_m / 2.45) ** 2, 25.0)
        self.P = np.diag([pos_var, pos_var, 25.0**2, 25.0**2])

        # Observation matrix H (observe position [e, n] only)
        self.H = np.array(
            [
                [1.0, 0.0, 0.0, 0.0],
                [0.0, 1.0, 0.0, 0.0],
            ],
            dtype=float,
        )

    @staticmethod
    def _measurement_cov(ellipse: ErrorEllipse) -> np.ndarray:
        """Build 2x2 measurement covariance matrix R in ENU meters from a 95% ErrorEllipse."""
        # Convert 95% semi-axes to 1-sigma (sqrt(chi2_95_2dof) = 2.4477)
        s_maj = max(ellipse.semi_major_m / 2.4477, 8.0)
        s_min = max(ellipse.semi_minor_m / 2.4477, 8.0)
        az = math.radians(ellipse.angle_deg)
        # Major axis unit vector in ENU: [sin(az), cos(az)], minor: [cos(az), -sin(az)]
        rot = np.array(
            [
                [math.sin(az), math.cos(az)],
                [math.cos(az), -math.sin(az)],
            ],
            dtype=float,
        )
        return rot @ np.diag([s_maj**2, s_min**2]) @ rot.T

    def update(
        self,
        meas_lat: float,
        meas_lon: float,
        meas_ellipse: ErrorEllipse,
        timestamp: datetime,
    ) -> tuple[float, float, float, float]:
        """Predict & update filter with a new triangulated fix.

        Returns: (lat, lon, speed_mps, course_deg)
        """
        ts = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
        dt = max(0.05, min(60.0, (ts - self.last_ts).total_seconds()))
        self.last_ts = ts

        # 1. State transition matrix F and white-noise acceleration process Q
        F = np.array(
            [
                [1.0, 0.0, dt, 0.0],
                [0.0, 1.0, 0.0, dt],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
            dtype=float,
        )
        q = self.process_accel_mps2**2
        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt3 * dt
        Q = q * np.array(
            [
                [dt4 / 4.0, 0.0, dt3 / 2.0, 0.0],
                [0.0, dt4 / 4.0, 0.0, dt3 / 2.0],
                [dt3 / 2.0, 0.0, dt2, 0.0],
                [0.0, dt3 / 2.0, 0.0, dt2],
            ],
            dtype=float,
        )

        # Predict
        x_pred = F @ self.x
        P_pred = F @ self.P @ F.T + Q

        # 2. Measurement update
        e_m, n_m = wgs84_to_enu(meas_lat, meas_lon, self.ref_lat, self.ref_lon)
        z = np.array([e_m, n_m], dtype=float)
        R = self._measurement_cov(meas_ellipse)

        y = z - (self.H @ x_pred)
        S = self.H @ P_pred @ self.H.T + R
        K = P_pred @ self.H.T @ np.linalg.inv(S)

        self.x = x_pred + K @ y
        I4 = np.eye(4)
        # Joseph stabilized covariance update
        ikh = I4 - K @ self.H
        self.P = ikh @ P_pred @ ikh.T + K @ R @ K.T

        # Clamp unrealistic speed spikes (> 120 m/s = 432 km/h) for ground/low-altitude VHF/UHF targets
        ve, vn = float(self.x[2]), float(self.x[3])
        speed = math.hypot(ve, vn)
        if speed > 120.0:
            scale = 120.0 / speed
            self.x[2] *= scale
            self.x[3] *= scale
            ve, vn, speed = float(self.x[2]), float(self.x[3]), 120.0

        course_deg = wrap_angle_360(math.degrees(math.atan2(ve, vn))) if speed >= 0.8 else 0.0
        est_lat, est_lon = enu_to_wgs84(float(self.x[0]), float(self.x[1]), self.ref_lat, self.ref_lon)
        return round(est_lat, 6), round(est_lon, 6), round(speed, 2), round(course_deg, 1)

    def current_state(self) -> tuple[float, float, float, float]:
        ve, vn = float(self.x[2]), float(self.x[3])
        speed = math.hypot(ve, vn)
        course_deg = wrap_angle_360(math.degrees(math.atan2(ve, vn))) if speed >= 0.8 else 0.0
        lat, lon = enu_to_wgs84(float(self.x[0]), float(self.x[1]), self.ref_lat, self.ref_lon)
        return round(lat, 6), round(lon, 6), round(speed, 2), round(course_deg, 1)
