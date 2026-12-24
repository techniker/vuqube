"""Magnetic declination from the World Magnetic Model.

WMM2025, valid from 2025.0 to 2030.0, produced by NOAA/NCEI and the British Geological
Survey and in the public domain:
https://www.ncei.noaa.gov/products/world-magnetic-model
The coefficients are those of WMM2025.COF as published there on 2024-12-11; the method is
that of its technical report, https://doi.org/10.25923/prbc-s316
"""
import datetime
import math

EPOCH = 2025.0
VALID_UNTIL = 2030.0

_DEGREE = 12
_RADIUS = 6371.2                      # km, the reference sphere of the model
_A, _F = 6378.137, 1 / 298.257223563  # WGS 84

# g, h in nT and their change per year, for degree n = 1 to 12, order m = 0 to n.
_COEFFICIENTS = [tuple(map(float, entry.split())) for entry in """
-29351.8 0 12 0, -1410.8 4545.4 9.7 -21.5, -2556.6 0 -11.6 0, 2951.1 -3133.6 -5.2 -27.7,
1649.3 -815.1 -8 -12.1, 1361 0 -1.3 0, -2404.1 -56.6 -4.2 4, 1243.8 237.5 0.4 -0.3,
453.6 -549.5 -15.6 -4.1, 895 0 -1.6 0, 799.5 278.6 -2.4 -1.1, 55.7 -133.9 -6 4.1,
-281.1 212 5.6 1.6, 12.1 -375.6 -7 -4.4, -233.2 0 0.6 0, 368.9 45.4 1.4 -0.5,
187.2 220.2 0 2.2, -138.7 -122.9 0.6 0.4, -142 43 2.2 1.7, 20.9 106.1 0.9 1.9,
64.4 0 -0.2 0, 63.8 -18.4 -0.4 0.3, 76.9 16.8 0.9 -1.6, -115.7 48.8 1.2 -0.4,
-40.9 -59.8 -0.9 0.9, 14.9 10.9 0.3 0.7, -60.7 72.7 0.9 0.9, 79.5 0 -0 0,
-77 -48.9 -0.1 0.6, -8.8 -14.4 -0.1 0.5, 59.3 -1 0.5 -0.8, 15.8 23.4 -0.1 0,
2.5 -7.4 -0.8 -1, -11.1 -25.1 -0.8 0.6, 14.2 -2.3 0.8 -0.2, 23.2 0 -0.1 0,
10.8 7.1 0.2 -0.2, -17.5 -12.6 0 0.5, 2 11.4 0.5 -0.4, -21.7 -9.7 -0.1 0.4,
16.9 12.7 0.3 -0.5, 15 0.7 0.2 -0.6, -16.8 -5.2 -0 0.3, 0.9 3.9 0.2 0.2, 4.6 0 -0 0,
7.8 -24.8 -0.1 -0.3, 3 12.2 0.1 0.3, -0.2 8.3 0.3 -0.3, -2.5 -3.3 -0.3 0.3,
-13.1 -5.2 0 0.2, 2.4 7.2 0.3 -0.1, 8.6 -0.6 -0.1 -0.2, -8.7 0.8 0.1 0.4,
-12.9 10 -0.1 0.1, -1.3 0 0.1 0, -6.4 3.3 0 0, 0.2 0 0.1 -0, 2 2.4 0.1 -0.2,
-1 5.3 -0 0.1, -0.6 -9.1 -0.3 -0.1, -0.9 0.4 0 0.1, 1.5 -4.2 -0.1 0, 0.9 -3.8 -0.1 -0.1,
-2.7 0.9 -0 0.2, -3.9 -9.1 -0 -0, 2.9 0 0 0, -1.5 0 -0 -0, -2.5 2.9 0 0.1,
2.4 -0.6 0 -0, -0.6 0.2 0 0.1, -0.1 0.5 -0.1 -0, -0.6 -0.3 0 -0, -0.1 -1.2 -0 0.1,
1.1 -1.7 -0.1 -0, -1 -2.9 -0.1 0, -0.2 -1.8 -0.1 0, 2.6 -2.3 -0.1 0, -2 0 0 0,
-0.2 -1.3 0 -0, 0.3 0.7 -0 0, 1.2 1 -0 -0.1, -1.3 -1.4 -0 0.1, 0.6 -0 -0 -0,
0.6 0.6 0.1 -0, 0.5 -0.1 -0 -0, -0.1 0.8 0 0, -0.4 0.1 0 -0, -0.2 -1 -0.1 -0,
-1.3 0.1 -0 0, -0.7 0.2 -0.1 -0.1
""".split(",")]


def _decimal_year(date):
    if isinstance(date, (int, float)):
        return float(date)
    start = datetime.date(date.year, 1, 1).toordinal()
    days = datetime.date(date.year + 1, 1, 1).toordinal() - start
    return date.year + (date.toordinal() - start) / days


def field(lat, lon, date, alt_km=0.0):
    """The magnetic field in nT as (north, east, down) at a WGS 84 position.

    `date` is a date, a datetime or a decimal year. Outside 2025-2030 the yearly change is
    carried on, which gets worse with time.
    """
    years = _decimal_year(date) - EPOCH
    # Close to a pole "north" loses its meaning, and the sums below their divisor.
    phi, lam = math.radians(max(-89.999, min(89.999, lat))), math.radians(lon)
    # Geodetic to spherical coordinates
    e2 = _F * (2 - _F)
    curvature = _A / math.sqrt(1 - e2 * math.sin(phi) ** 2)
    p = (curvature + alt_km) * math.cos(phi)
    z = (curvature * (1 - e2) + alt_km) * math.sin(phi)
    r = math.hypot(p, z)
    s, c = z / r, p / r  # sine and cosine of the geocentric latitude

    # Schmidt semi-normalised Legendre functions P[n][m] of s, and dP by latitude
    P = [[1.0]]
    dP = [[0.0]]
    for n in range(1, _DEGREE + 1):
        row, slope = [], []
        for m in range(n + 1):
            if m == n:
                k = 1.0 if n == 1 else math.sqrt((2 * n - 1) / (2 * n))
                row.append(k * c * P[n - 1][n - 1])
                slope.append(k * (c * dP[n - 1][n - 1] - s * P[n - 1][n - 1]))
            else:
                root = math.sqrt(n * n - m * m)
                a = (2 * n - 1) / root
                below = math.sqrt((n - 1) ** 2 - m * m) / root if m < n - 1 else 0.0
                older = P[n - 2][m] if m < n - 1 else 0.0
                older_slope = dP[n - 2][m] if m < n - 1 else 0.0
                row.append(a * s * P[n - 1][m] - below * older)
                slope.append(a * (s * dP[n - 1][m] + c * P[n - 1][m]) - below * older_slope)
        P.append(row)
        dP.append(slope)

    north = east = down = 0.0
    entries = iter(_COEFFICIENTS)
    for n in range(1, _DEGREE + 1):
        scale = (_RADIUS / r) ** (n + 2)
        for m in range(n + 1):
            g, h, g_rate, h_rate = next(entries)
            g += years * g_rate
            h += years * h_rate
            cosine, sine = math.cos(m * lam), math.sin(m * lam)
            along = g * cosine + h * sine
            north -= scale * along * dP[n][m]
            east += scale * m * (g * sine - h * cosine) * P[n][m] / c
            down -= scale * (n + 1) * along * P[n][m]
    turn = math.asin(s) - phi  # back to the geodetic horizon
    return (north * math.cos(turn) - down * math.sin(turn), east,
            north * math.sin(turn) + down * math.cos(turn))


def declination(lat, lon, date, alt_km=0.0):
    """How far magnetic north lies east of true north, in deg.

    True heading = magnetic heading + declination.
    """
    north, east, _ = field(lat, lon, date, alt_km)
    return math.degrees(math.atan2(east, north))
