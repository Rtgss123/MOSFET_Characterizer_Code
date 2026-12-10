import csv
import math
import statistics
import time
from pathlib import Path

import serial
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.styles import Alignment, Font, PatternFill

# --------------- SETTINGS / EXISTING CALIBRATION -----------------
PORT = "COM4"
BAUD = 115200
START_TIMEOUT_S = 120
SWEEP_TIMEOUT_S = 240
EXPECTED_TRANSFER_POINTS = 1091

DAC_VREF = 3.272
ADC_VREF = 3.272
MAX_CODE = 4095.0
DAC1_GAIN = 3.0694
DAC2_GAIN = 3.0967
CURRENT_AMP_GAIN = (21.252)*1
SHUNT_OHMS = 1.06
CURRENT_ADC_OFFSET = 10
VDS_DIVIDER = (267.07 / (991.0 + 267.07))*1.01
VGS_DIVIDER = (266.97 / (991.0 + 266.97))*1.155

CURRENT_WARNING_MA = 70.0 


OUTPUT_LEGEND_SOURCE = "measured"
FIT_MIN_FRACTION = 0.20
FIT_MAX_FRACTION = 0.80
MIN_TRANSFER_POINTS = 8
SATURATION_MARGIN_V = 0.10
# Requirements for a trustworthy lambda regression.
MIN_OUTPUT_POINTS = 8
MIN_OUTPUT_VDS_SPAN = 1.0
MIN_OUTPUT_ID_MA = 0.5
MIN_OUTPUT_R2 = 0.80
MAX_REASONABLE_LAMBDA = 1.0  # 1/V. Reject clearly unstable fits.
MAX_OUTPUT_VGS_DRIFT_V = 0.505  


SAT_WINDOW_POINTS = 7            
SAT_CONFIRM_WINDOWS = 4         
SAT_MAX_REL_SLOPE_PER_V = 0.10  
SAT_MIN_REL_SLOPE_PER_V = -0.02  
SAT_STABLE_FRACTION = 0.80      # At least 80% of later windows must qualify.
SAT_ONSET_MARGIN_POINTS = 2     
SAT_MIN_WINDOW_VDS_SPAN = 0.025 

SUMMARY_FILE = Path("mosfet_characterization_summary.xlsx")
DETAIL_FILE = Path("mosfet_two_sweeps_detailed.xlsx")
TRANSFER_CSV = Path("mosfet_transfer_sweep.csv")
OUTPUT_CSV = Path("mosfet_output_sweep_all_gate_settings.csv")
PARAM_CSV = Path("mosfet_extracted_kn_vt_lambda.csv")

HEADER = ["dac1_code", "dac2_code", "current_adc_raw", "vds_adc_raw", "vgs_adc_raw"]
RAW_HEADER = [
    "dac1_code", "dac1_output_V", "Vdd_V", "dac2_code", "dac2_output_V",
    "gate_voltage_V", "current_adc_raw", "drain_current_mA",
    "vds_adc_raw", "VDS_V", "vgs_adc_raw", "VGS_V",
]
COLORS = ("2166D1", "E07822", "008C81", "8A55B8", "C44E52", "3D869B")


def parse_row(line):
    fields = next(csv.reader([line]))
    if len(fields) != 5:
        raise ValueError(f"Expected five MCU columns: {fields}")
    d1, d2, a0, a1, a3 = map(int, fields)
    if any(not 0 <= x <= 4095 for x in (d1, d2, a0, a1, a3)):
        raise ValueError(f"DAC/ADC reading outside 0..4095: {fields}")
    d1_v = d1 * DAC_VREF / MAX_CODE
    d2_v = d2 * DAC_VREF / MAX_CODE
    id_ma = max(0.0, a0 - CURRENT_ADC_OFFSET) * ADC_VREF / MAX_CODE
    id_ma = id_ma / CURRENT_AMP_GAIN / SHUNT_OHMS * 1000.0
    vds = a1 * ADC_VREF / MAX_CODE / VDS_DIVIDER
    vgs = a3 * ADC_VREF / MAX_CODE / VGS_DIVIDER
    return [d1, d1_v, d1_v * DAC1_GAIN, d2, d2_v, d2_v * DAC2_GAIN,
            a0, id_ma, a1, vds, a3, vgs]


def capture():
    transfer, curves = [], []
    status = {"transfer": "NOT RECEIVED", "output": "NOT RECEIVED",
              "tripped": False, "trip_phase": None}
    phase, curve = None, None
    got_header = False
    deadline = time.monotonic() + START_TIMEOUT_S
    print(f"Listening on {PORT} at {BAUD} baud. Press RESET on STM32 now.")
    with serial.Serial(PORT, BAUD, timeout=1) as port:
        port.reset_input_buffer()
        while time.monotonic() < deadline:
            line = port.readline().decode("ascii", errors="replace").strip()
            if not line:
                continue
            if line == "BEGIN_TRANSFER":
                if phase is not None:
                    raise ValueError("Overlapping sweeps")
                phase, got_header = "transfer", False
                status["transfer"] = "IN PROGRESS"
                deadline = time.monotonic() + SWEEP_TIMEOUT_S
                print("Transfer sweep started")
                continue
            if line.startswith("BEGIN_OUTPUT,"):
                if phase is not None:
                    raise ValueError("Overlapping sweeps")
                code = int(line.split(",", 1)[1])
                if any(c["gate_code"] == code for c in curves):
                    raise ValueError("Repeated gate code in output sweeps")
                curve = {"gate_code": code, "rows": [], "status": "IN PROGRESS"}
                curves.append(curve)
                phase, got_header = "output", False
                status["output"] = "IN PROGRESS"
                deadline = time.monotonic() + SWEEP_TIMEOUT_S
                print(f"Output sweep started; programmed gate ~{code*DAC_VREF/MAX_CODE*DAC2_GAIN:.3f} V")
                continue
            if line == "TRIP_CURRENT_LIMIT":
                status["tripped"] = True
                status["trip_phase"] = phase
                if phase == "transfer":
                    status["transfer"] = "CURRENT LIMIT TRIPPED"
                if phase == "output" and curve is not None:
                    curve["status"] = "CURRENT LIMIT TRIPPED"
                print("WARNING: MCU current-limit trip; saving partial data")
                continue
            if line == "END_TRANSFER":
                if phase != "transfer" or not got_header:
                    raise ValueError("Unexpected END_TRANSFER")
                if status["transfer"] == "IN PROGRESS":
                    status["transfer"] = "COMPLETE"
                phase = None
                print(f"Transfer finished: {len(transfer)} points")
                deadline = time.monotonic() + SWEEP_TIMEOUT_S
                continue
            if line.startswith("END_OUTPUT,"):
                if phase != "output" or not got_header:
                    raise ValueError("Unexpected END_OUTPUT")
                code = int(line.split(",", 1)[1])
                if code != curve["gate_code"]:
                    raise ValueError("Mismatched end-of-curve gate code")
                if curve["status"] == "IN PROGRESS":
                    curve["status"] = "COMPLETE"
                print(f"Output finished: {len(curve['rows'])} points")
                phase, curve = None, None
                deadline = time.monotonic() + SWEEP_TIMEOUT_S
                continue
            if line == "ALL_SWEEPS_DONE":
                if phase is not None:
                    raise ValueError("MCU finished before closing current sweep")
                break
            if phase is None:
                continue
            if not got_header:
                if next(csv.reader([line])) != HEADER:
                    raise ValueError(f"Unexpected serial CSV header: {line}")
                got_header = True
                continue
            row = parse_row(line)
            if phase == "transfer":
                transfer.append(row)
                if len(transfer) % 100 == 0:
                    print(f"  Transfer {len(transfer)} points")
            else:
                if row[3] != curve["gate_code"]:
                    raise ValueError("Gate DAC changed during held-gate drain sweep")
                curve["rows"].append(row)
                if len(curve["rows"]) % 100 == 0:
                    print(f"  Output {len(curve['rows'])} points")
            if row[7] >= CURRENT_WARNING_MA:
                print(f"WARNING: reported ID = {row[7]:.2f} mA")
        else:
            raise TimeoutError("Timed out waiting for MCU sweep data")
    if not transfer:
        raise ValueError("No transfer sweep received")
    if curves:
        status["output"] = ("CURRENT LIMIT TRIPPED" if status["tripped"]
                            and status["trip_phase"] == "output" else "COMPLETE")
    return transfer, curves, status


# ------------------ REGRESSION / PARAMETER EXTRACTION ------------------

def regression(xs, ys):
    if len(xs) < 2 or len(xs) != len(ys):
        raise ValueError("Insufficient regression measurements")
    xm, ym = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x-xm)**2 for x in xs)
    if sxx < 1e-12:
        raise ValueError("Insufficient variation in regression x-axis")
    slope = sum((x-xm)*(y-ym) for x, y in zip(xs, ys)) / sxx
    intercept = ym - slope*xm
    syy = sum((y-ym)**2 for y in ys)
    error = sum((y-slope*x-intercept)**2 for x, y in zip(xs, ys))
    r2 = 1.0 - error/syy if syy > 1e-14 else (1.0 if error < 1e-14 else 0.0)
    return slope, intercept, r2


def root_current_fit(points, lam):
    xs = [r[11] for r in points]  # Measured VGS
    ys = [math.sqrt(r[7] / (1.0 + lam*r[9])) for r in points]
    slope, intercept, r2 = regression(xs, ys)
    if slope <= 0:
        raise ValueError("Nonpositive transfer slope")
    return {"vt": -intercept/slope, "kn": 2.0*slope*slope/1000.0,
            "r2": r2, "n": len(points), "slope": slope,
            "intercept": intercept, "lam_used": lam}


def transfer_fit(rows, lam=0.0):
    """Preserve 20%-80% selection and saturation check from first method."""
    positive = [(i, r) for i, r in enumerate(rows)
                if r[7] > 0.0 and math.isfinite(r[9]) and math.isfinite(r[11])]
    if len(positive) < MIN_TRANSFER_POINTS:
        return None, set(), "Not enough positive transfer currents"
    peak = max(r[7] for _, r in positive)
    candidates = [(i, r) for i, r in positive
                  if FIT_MIN_FRACTION*peak <= r[7] <= FIT_MAX_FRACTION*peak]
    if len(candidates) < MIN_TRANSFER_POINTS:
        return None, set(), "Not enough transfer data within 20%-80% current window"
    try:
        preliminary = root_current_fit([r for _, r in candidates], lam)
        selected = [(i, r) for i, r in candidates
                    if r[9] >= max(0.0, r[11]-preliminary["vt"]) + SATURATION_MARGIN_V]
        if len(selected) < MIN_TRANSFER_POINTS:
            return None, set(), "Not enough transfer points satisfying saturation"
        fit = root_current_fit([r for _, r in selected], lam)
        revised = [(i, r) for i, r in candidates
                   if r[9] >= max(0.0, r[11]-fit["vt"]) + SATURATION_MARGIN_V]
        if len(revised) >= MIN_TRANSFER_POINTS:
            selected = revised
            fit = root_current_fit([r for _, r in selected], lam)
        if not math.isfinite(fit["vt"]) or fit["vt"] >= max(r[11] for _, r in selected):
            return None, set(), "Invalid extracted threshold voltage"
        return fit, {i for i, _ in selected}, "" if fit["r2"] >= 0.98 else "Transfer fit R2 below 0.98"
    except ValueError as exc:
        return None, set(), str(exc)


def detect_saturation_points(rows):
    """Detect a small, sustained positive ID-vs-VDS slope without using VT.

    Operates on measured VDS and ID; excludes near-zero current. Returns
    original row indices so the selected points can be inspected in Excel.
    A flat region only counts if it continues through most of the remaining
    curve, rather than being one short, noisy plateau.
    """
    if not rows:
        return [], None, "Empty output curve"

    peak_id_ma = max(r[7] for r in rows)
    min_id_ma = max(MIN_OUTPUT_ID_MA, 0.05 * peak_id_ma)
    eligible = sorted(
        ((i, r) for i, r in enumerate(rows)
         if r[7] >= min_id_ma and math.isfinite(r[9])
         and math.isfinite(r[7])),
        key=lambda pair: pair[1][9]
    )

    required = max(MIN_OUTPUT_POINTS, SAT_WINDOW_POINTS + SAT_CONFIRM_WINDOWS)
    if len(eligible) < required:
        return [], None, "Too few measurements above minimum drain current"

    # A rolling linear regression is less vulnerable to quantization than
    # using the difference between two adjacent ADC samples.
    relative_slopes = []
    for first in range(len(eligible) - SAT_WINDOW_POINTS + 1):
        window = [r for _, r in eligible[first:first + SAT_WINDOW_POINTS]]
        xs = [r[9] for r in window]
        ys = [r[7] for r in window]
        if max(xs) - min(xs) < SAT_MIN_WINDOW_VDS_SPAN:
            relative_slopes.append(None)
            continue
        try:
            slope, _intercept, _r2 = regression(xs, ys)
        except ValueError:
            relative_slopes.append(None)
            continue
        relative_slopes.append(slope / statistics.mean(ys))

    def is_flat(relative_slope):
        return (
            relative_slope is not None
            and SAT_MIN_REL_SLOPE_PER_V <= relative_slope
            <= SAT_MAX_REL_SLOPE_PER_V
        )

    # Find the first series of qualifying windows that remains stable over
    # most of the *rest* of the sweep. This avoids matching a brief noisy dip.
    for first in range(len(relative_slopes) - SAT_CONFIRM_WINDOWS + 1):
        if not all(is_flat(v) for v in
                   relative_slopes[first:first + SAT_CONFIRM_WINDOWS]):
            continue
        later = relative_slopes[first:]
        stable_fraction = sum(is_flat(v) for v in later) / len(later)
        if stable_fraction < SAT_STABLE_FRACTION:
            continue

        # Start at the center of the first flat window, then skip two
        # additional points to keep the knee out of the linear fit.
        onset = first + SAT_WINDOW_POINTS // 2 + SAT_ONSET_MARGIN_POINTS
        selected = eligible[onset:]
        if not selected:
            continue
        return ([i for i, _ in selected], selected[0][1][9], "Detected")

    return [], None, "No sustained low-slope saturation region detected"


def lambda_from_curves(curves, vt):
    """Fit measured ID = slope*VDS + intercept after automatic detection.

    VT is deliberately not used to choose saturation points. Lambda is
    slope/intercept (not slope/average measured current). Returns the median
    of eligible curve lambdas; does not fabricate a fit for a short sweep.
    """
    details = []
    good_values = []
    for curve in curves:
        rows = curve["rows"]
        result = {
            "vgs": statistics.mean(r[11] for r in rows) if rows else None,
            "n": 0, "span": 0.0, "r2": None, "lam": None,
            "vgs_span": 0.0, "used": False,
            "start_vds": None, "slope": None, "intercept": None,
            "selected_indices": [], "reason": "Not enough output data"
        }
        if not rows:
            details.append(result)
            continue

        result["vgs_span"] = max(r[11] for r in rows) - min(r[11] for r in rows)
        selected_indices, start_vds, detection_reason = detect_saturation_points(rows)
        result["selected_indices"] = selected_indices
        result["start_vds"] = start_vds
        points = [rows[i] for i in selected_indices]
        result["n"] = len(points)
        if points:
            result["span"] = max(r[9] for r in points) - min(r[9] for r in points)

        if result["vgs_span"] > MAX_OUTPUT_VGS_DRIFT_V:
            result["reason"] = "Measured gate voltage varied during drain sweep"
        elif not selected_indices:
            result["reason"] = detection_reason
        elif result["n"] < MIN_OUTPUT_POINTS:
            result["reason"] = "Too few automatically detected saturation points"
        elif result["span"] < MIN_OUTPUT_VDS_SPAN:
            result["reason"] = "Insufficient detected saturation VDS span"
        else:
            xs = [r[9] for r in points]
            ys = [r[7] for r in points]
            try:
                slope, intercept, r2 = regression(xs, ys)
                result["slope"], result["intercept"], result["r2"] = (
                    slope, intercept, r2
                )
                if intercept <= 0:
                    result["reason"] = "Nonpositive fitted ID intercept"
                elif slope < 0:
                    result["reason"] = "Negative fitted saturation slope"
                else:
                    lam = slope / intercept
                    result["lam"] = lam
                    if not (0 <= lam <= MAX_REASONABLE_LAMBDA):
                        result["reason"] = "Unreliable lambda magnitude"
                    elif r2 < MIN_OUTPUT_R2:
                        result["reason"] = "Output fit R2 too low"
                    else:
                        result["used"] = True
                        result["reason"] = "Included"
                        good_values.append(lam)
            except ValueError as exc:
                result["reason"] = str(exc)
        details.append(result)
    return (statistics.median(good_values) if good_values else None), details


def extract_all(transfer, curves):
    """Return final VT/kn and both stages of lambda estimation.

    lambda_pre:  output ID-vs-VDS fits selected using uncorrected VT.
    lambda_post: output fits selected using lambda-corrected VT.
    lambda_used: lambda actually used in the final transfer correction.

    Pre/post lambda will typically be identical because current-based saturation
    detection does not depend on VT. We report both for compatibility.
    """
    initial, initial_selected, initial_note = transfer_fit(transfer, 0.0)
    if initial is None:
        return (None, None, initial_selected, None, [], initial_note,
                None, None, [], [])

    if not curves or not any(c["rows"] for c in curves):
        return (initial, initial, initial_selected, None, [],
                "No output curves; uncorrected fit only",
                None, None, [], [])

    lambda_pre, pre_details = lambda_from_curves(curves, initial["vt"])
    if lambda_pre is None:
        return (initial, initial, initial_selected, None, pre_details,
                "No trustworthy lambda fit; uncorrected VT and kn retained",
                None, None, pre_details, [])

    corrected, selected, note = transfer_fit(transfer, lambda_pre)
    if corrected is None:
        return (initial, initial, initial_selected, None, pre_details,
                f"Initial lambda fitted but transfer correction failed: {note}",
                lambda_pre, None, pre_details, [])

    # For slope-based saturation selection, updating VT does not move the
    # output fit window. This preserves the old pre/post reporting interface.
    lambda_post, post_details = lambda_from_curves(curves, corrected["vt"])

    lambda_used = lambda_pre
    stats_used = pre_details
    if lambda_post is not None:
        refined, refined_selected, refined_note = transfer_fit(transfer, lambda_post)
        if refined is not None:
            lambda_used = lambda_post
            stats_used = post_details
            corrected, selected, note = refined, refined_selected, refined_note
        else:
            note = (note + "; " if note else "") + (
                f"Post-adjustment lambda found but second transfer fit failed: {refined_note}"
            )
    else:
        note = (note + "; " if note else "") + (
            "Post-adjustment lambda unavailable; initial lambda retained"
        )

    used_count = sum(1 for c in stats_used if c["used"])
    if used_count == 1:
        note = (note + "; " if note else "") + (
            "Lambda estimated from only one output curve"
        )

    return (corrected, initial, selected, lambda_used, stats_used, note,
            lambda_pre, lambda_post, pre_details, post_details)


# --------------------------- EXCEL / CSV -----------------------------

def style(ws, widths=None):
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 29
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="17365D")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for col, width in (widths or {}).items():
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, float):
                cell.number_format = "0.000000"


def nice_step(span):
    if span <= 0:
        return 0.2
    rough = span/6.0
    power = 10.0**math.floor(math.log10(rough))
    for n in (1, 2, 2.5, 5, 10):
        if n*power >= rough:
            return n*power
    return 10*power


def axes(chart, xs, ys):
    chart.x_axis.axPos, chart.y_axis.axPos = "b", "l"
    chart.x_axis.delete, chart.y_axis.delete = False, False
    chart.x_axis.tickLblPos = chart.y_axis.tickLblPos = "nextTo"
    chart.x_axis.majorTickMark = chart.y_axis.majorTickMark = "out"
    chart.x_axis.crosses = chart.y_axis.crosses = "min"
    xmax, ymax = max(xs), max(ys)
    dx = 0.5 if max(xs)-min(xs) <= 5 else nice_step(max(xs)-min(xs))
    dy = nice_step(ymax)
    chart.x_axis.scaling.min = chart.y_axis.scaling.min = 0
    chart.x_axis.scaling.max = max(dx, math.ceil(xmax/dx)*dx)
    chart.y_axis.scaling.max = max(dy, math.ceil(ymax/dy)*dy)
    chart.x_axis.majorUnit, chart.y_axis.majorUnit = dx, dy
    chart.x_axis.numFmt = "0.0" if dx >= 0.1 else "0.00"
    chart.y_axis.numFmt = "0" if dy >= 1 else ("0.0" if dy >= 0.1 else "0.00")


def output_curve_label(curve):
    """Generate an automatic VGS label using values received from STM32."""
    if OUTPUT_LEGEND_SOURCE == "measured":
        measured = statistics.mean(r[11] for r in curve["rows"])
        return f"Measured VGS = {measured:.3f} V"
    if OUTPUT_LEGEND_SOURCE == "setpoint":
        code = curve["gate_code"]
        nominal = code * DAC_VREF / MAX_CODE * DAC2_GAIN
        return f"VGS setpoint = {nominal:.3f} V"
    raise ValueError('OUTPUT_LEGEND_SOURCE must be "measured" or "setpoint"')


def add_graphs(transfer_ws, output_ws, ranges):
    # Transfer: plot EVERY original measurement; no labels on points.
    chart = ScatterChart()
    chart.title = "ID vs VGS"
    chart.x_axis.title = "Measured VGS (V)"
    chart.y_axis.title = "Drain current ID (mA)"
    chart.scatterStyle = "marker"
    chart.width, chart.height = 25, 16
    chart.legend = None
    axes(chart, [transfer_ws.cell(i, 5).value for i in range(2, transfer_ws.max_row+1)],
         [transfer_ws.cell(i, 3).value for i in range(2, transfer_ws.max_row+1)])
    s = Series(Reference(transfer_ws, min_col=3, min_row=2, max_row=transfer_ws.max_row),
               Reference(transfer_ws, min_col=5, min_row=2, max_row=transfer_ws.max_row),
               title="Measured ID")
    s.marker.symbol, s.marker.size = "circle", 3
    s.marker.graphicalProperties.solidFill = "2166D1"
    s.marker.graphicalProperties.line.solidFill = "2166D1"
    s.graphicalProperties.line.noFill = True
    chart.series.append(s)
    transfer_ws.add_chart(chart, "J2")

    if not ranges:
        return
    chart = ScatterChart()
    chart.title = "ID vs VDS — multiple held VGS values"
    chart.x_axis.title = "Measured VDS (V)"
    chart.y_axis.title = "Drain current ID (mA)"
    chart.scatterStyle = "lineMarker"
    chart.width, chart.height = 27, 16
    chart.legend.position = "b"
    axes(chart, [r[9] for c in ranges for r in c["rows"]],
         [r[7] for c in ranges for r in c["rows"]])
    for i, c in enumerate(ranges):
        start, end = c["start"], c["end"]
        # Recalculate legend from the current sweep, no hardcoded gate codes.
        name = output_curve_label(c)
        s = Series(Reference(output_ws, min_col=3, min_row=start, max_row=end),
                   Reference(output_ws, min_col=4, min_row=start, max_row=end),
                   title=name)
        color = COLORS[i % len(COLORS)]
        s.marker.symbol, s.marker.size = "circle", 3
        s.marker.graphicalProperties.solidFill = color
        s.marker.graphicalProperties.line.solidFill = color
        s.graphicalProperties.line.solidFill = color
        s.graphicalProperties.line.width = 16000
        chart.series.append(s)
    output_ws.add_chart(chart, "G2")


def save_csv(path, columns, data):
    with path.open("w", newline="", encoding="utf8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(data)
    print("Saved", path.resolve())


def save(transfer, curves, status, result, baseline, selected, lam, stats, note,
         lambda_pre, lambda_post, pre_details, post_details):
    wb = Workbook()
    tw = wb.active
    tw.title = "ID vs VGS"
    tw.append(["Vdd (V)", "Gate Voltage (V)", "Drain Current (mA)",
               "VDS (V)", "VGS (V)", "VT (V)", "kn (A/V^2)", "lambda (1/V)"])
    for r in transfer:
        tw.append([r[2], r[5], r[7], r[9], r[11]])
    tw["F2"] = result["vt"] if result else "N/A"
    tw["G2"] = result["kn"] if result else "N/A"
    tw["H2"] = lam if lam is not None else "N/A"
    style(tw, {"A": 17, "B": 22, "C": 23, "D": 18, "E": 18,
               "F": 17, "G": 21, "H": 18})

    ow = wb.create_sheet("ID vs VDS")
    # Output view shows actual measured VOLTAGES, not programmed DAC codes.
    ow.append(["Vdd (V)", "Gate Voltage (V)", "Drain Current (mA)",
               "VDS (V)", "VGS (V)"])
    ranges = []
    for curve in curves:
        if not curve["rows"]:
            continue
        start = ow.max_row + 1
        for r in curve["rows"]:
            ow.append([r[2], r[5], r[7], r[9], r[11]])
        ranges.append({**curve, "start": start, "end": ow.max_row})
    style(ow, {"A": 17, "B": 22, "C": 23, "D": 18, "E": 18})
    add_graphs(tw, ow, ranges)

    sw = wb.create_sheet("Parameter Results")
    sw.append(["Parameter", "Value"])
    info = [
        ("Output saturation detection", "Sustained low normalized dID/dVDS"),
        ("Max normalized local slope (1/V)", SAT_MAX_REL_SLOPE_PER_V),
        ("Slope window (points)", SAT_WINDOW_POINTS),
        ("Required consecutive flat windows", SAT_CONFIRM_WINDOWS),
        ("Transfer sweep", status["transfer"]),
        ("Transfer points", len(transfer)),
        ("Output sweeps", status["output"]),
        ("Output curves", len(curves)),
        ("Output measurements", sum(len(c["rows"]) for c in curves)),
        ("Current-limit trip", "YES" if status["tripped"] else "NO"),
        ("Trip phase", status["trip_phase"] or "None"),
        ("VT corrected (V)", result["vt"] if result else "N/A"),
        ("kn corrected (A/V^2)", result["kn"] if result else "N/A"),
        ("Lambda pre-adjustment (1/V)", lambda_pre if lambda_pre is not None else "N/A"),
        ("Lambda post-adjustment (1/V)", lambda_post if lambda_post is not None else "N/A"),
        ("Lambda used in final fit (1/V)", lam if lam is not None else "N/A"),
        ("Corrected transfer R2", result["r2"] if result else "N/A"),
        ("Uncorrected VT (V)", baseline["vt"] if baseline else "N/A"),
        ("Uncorrected kn (A/V^2)", baseline["kn"] if baseline else "N/A"),
        ("Fit points", result["n"] if result else 0),
        ("Calculation notes", note or "None"),
        ("Safety", "STM32: 70 mA sweep stop; 80 mA emergency cutoff; use hardware limiting"),
    ]
    for key, value in info:
        sw.append([key, value])
    sw.append([None, None])
    sw.append(["Measured VGS (V)", "Lambda pre (1/V)", "Lambda post (1/V)",
               "Lambda used (1/V)", "R2 used", "Sat. points", "VDS span (V)",
               "Included?", "Reason", "Gate drift (V)",
               "Detected onset VDS (V)", "Fitted slope (mA/V)",
               "Fitted intercept (mA)"])
    for i, (curve, detail) in enumerate(zip(curves, stats)):
        pre = pre_details[i]["lam"] if i < len(pre_details) else None
        post = post_details[i]["lam"] if i < len(post_details) else None
        sw.append([detail["vgs"], pre, post, detail["lam"], detail["r2"],
                   detail["n"], detail["span"],
                   "YES" if detail["used"] else "NO", detail["reason"],
                   detail["vgs_span"], detail["start_vds"],
                   detail["slope"], detail["intercept"]])
    style(sw, {"A": 34, "B": 26, "C": 26, "D": 27, "E": 17,
               "F": 17, "G": 19, "H": 17, "I": 43, "J": 19,
               "K": 23, "L": 23, "M": 26})
    wb.save(SUMMARY_FILE)
    print("Saved", SUMMARY_FILE.resolve())

    # Detailed workbook intentionally retains original DAC/ADC readings for diagnostics.
    detailed = Workbook()
    rt = detailed.active
    rt.title = "Transfer Raw"
    rt.append(RAW_HEADER + ["ID corrected for lambda (mA)", "Model fitted ID (mA)", "Fit selected"])
    for i, r in enumerate(transfer):
        corrected_id = r[7] / (1 + lam*r[9]) if lam is not None else None
        model = (0.5 * result["kn"] * 1000.0 * max(0.0, r[11]-result["vt"])**2
                 * (1.0 + (lam or 0.0)*r[9])) if result else None
        rt.append(r + [corrected_id, model, int(i in selected)])
    style(rt, {chr(65+i): 20 for i in range(15)})
    ro = detailed.create_sheet("Output Raw")
    ro.append(RAW_HEADER + ["Held measured VGS average (V)",
                            "Selected for lambda fit"] )
    for curve_number, c in enumerate(curves):
        vg = statistics.mean(r[11] for r in c["rows"]) if c["rows"] else None
        fit_indices = (set(stats[curve_number]["selected_indices"])
                       if curve_number < len(stats) and stats[curve_number]["used"]
                       else set())
        for point_number, r in enumerate(c["rows"]):
            ro.append(r + [vg, int(point_number in fit_indices)])
    style(ro, {chr(65+i): 20 for i in range(14)})
    detailed.save(DETAIL_FILE)
    print("Saved", DETAIL_FILE.resolve())

    save_csv(TRANSFER_CSV, RAW_HEADER, transfer)
    # The output CSV focuses on voltages; DAC codes are kept only in detailed raw data.
    save_csv(OUTPUT_CSV, ["Vdd_V", "Gate_V", "ID_mA", "VDS_V", "VGS_V"],
             [[r[2], r[5], r[7], r[9], r[11]] for c in curves for r in c["rows"]])
    save_csv(PARAM_CSV, ["parameter", "value"], info)


def main():
    try:
        transfer, curves, status = capture()
        (result, baseline, selected, lam, stats, note,
         lambda_pre, lambda_post, pre_details, post_details) = extract_all(
            transfer, curves
        )
        if len(transfer) != EXPECTED_TRANSFER_POINTS:
            note = f"Transfer incomplete ({len(transfer)}/{EXPECTED_TRANSFER_POINTS}); " + note
        if status["tripped"]:
            note += "; MCU current trip occurred"
        save(transfer, curves, status, result, baseline, selected, lam, stats, note,
             lambda_pre, lambda_post, pre_details, post_details)
        print("\n===== EXTRACTED RESULTS =====")
        fmt_lambda = lambda value: f"{value:.6f} 1/V" if value is not None else "N/A"
        print("\n===== AUTOMATIC OUTPUT SATURATION DETECTION =====")
        for curve, detail in zip(curves, stats):
            onset = (f"{detail['start_vds']:.3f} V"
                     if detail["start_vds"] is not None else "none")
            print(f"Gate DAC {curve['gate_code']}: onset={onset}, "
                  f"points={detail['n']}, fit={detail['reason']}")
        print("Lambda before correction:", fmt_lambda(lambda_pre))
        print("Lambda after correction: ", fmt_lambda(lambda_post))
        print("Lambda used in final fit:", fmt_lambda(lam))
        if result:
            label = "lambda-corrected" if lam is not None else "uncorrected fallback"
            print(f"VT = {result['vt']:.6f} V; kn = {result['kn']:.8f} A/V^2 ({label})")
        else:
            print("VT / kn unavailable")
        print(note)
        if status["tripped"]:
            print("WARNING: MCU current trip occurred; inspect circuit before restarting")
    except (OSError, ValueError, TimeoutError, serial.SerialException) as exc:
        print("ERROR:", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
