# Run the benchmark's cases with BattMo.jl and write the curves, as benchmark_runner.py does with
# PyBaMM. Called by benchmark_battmo.py, which takes the cases from simulation_protocol.py (the model,
# currents in ampere, positive for discharge, cut-offs, time steps, measured current profiles) and
# turns the curves into the benchmark's results, so this script decides no sign, rate, cut-off or
# step.
#
# The discretization is the benchmark's: MESH_POINTS finite volumes in every domain and backward
# Euler on the same grid as PyBaMM's runs, steps of the case's time step from t = 0 for at most the
# case's step count (a measured profile steps at its own sample times), at full current from the
# first step, so BattMo's current ramp is switched off. A case that doesn't complete that way (Newton
# can fail to converge from the zero-current initial state when the overpotential is large) is run
# again with BattMo's own ramp over its first seconds, and says so ("current_ramp"). Every run is
# isothermal: BattMo has no counterpart of the lumped thermal model PyBaMM runs on files with thermal
# properties.
#
# Each case is solved once to warm up (discarded; it includes compiling, which BattMo repeats for
# each file given as function strings), then REPEATS times. The wall time includes reading the BPX
# file, setting up and solving; the median is reported.
#
#   julia --startup-file=no --project=<environment with BattMo> scripts/battmo_runner.jl cases.json curves.json

started = time()
using BattMo
using Logging: NullLogger, with_logger
const import_s = time() - started

const REPEATS = 3
const MESH_POINTS = 20
const GRID_SETTINGS = (
    "NegativeElectrodeCoatingGridPoints", "SeparatorGridPoints", "PositiveElectrodeCoatingGridPoints",
    "NegativeElectrodeParticleGridPoints", "PositiveElectrodeParticleGridPoints",
)

first_line(e) = first(first(split(sprint(showerror, e), '\n')), 300)

function median_of(x)
    s = sort(x)
    n = length(s)
    return isodd(n) ? s[(n + 1) ÷ 2] : (s[n ÷ 2] + s[n ÷ 2 + 1]) / 2
end

# BattMo prints its input validation and reports each BPX conversion as log messages
quietly(f) = redirect_stdout(() -> with_logger(f, NullLogger()), devnull)

function run_case(path, case, max_steps; ramp = false)
    cell_parameters = load_cell_parameters(; from_bpx_file_path = path)
    protocol = load_cycling_protocol(; from_bpx_file_path = path)
    time_steps = nothing
    if isnothing(case["current_A"])
        for key in ("DRate", "InitialControl", "TotalNumberOfCycles")
            delete!(protocol.all, key)
        end
        protocol["Protocol"] = "InputCurrentSeries"
        protocol["Times"] = Float64.(case["times_s"])
        protocol["Currents"] = Float64.(case["currents_A"])
    else
        # BattMo's DRate is relative to the capacity it computes from the parameters, not to the
        # file's nominal capacity
        protocol["DRate"] = case["current_A"] / compute_cell_theoretical_capacity(cell_parameters)
        # The same grid and time limit as PyBaMM's run; BattMo would otherwise start with a half step
        # and stop after 1.1 h / DRate
        time_steps = fill(Float64(case["time_step_s"]), max_steps)
    end
    model_settings = load_model_settings(; from_default_set = "p2d")
    ramp || delete!(model_settings.all, "RampUp")
    simulation_settings = load_simulation_settings(; from_default_set = "p2d")
    for key in GRID_SETTINGS
        simulation_settings[key] = MESH_POINTS
    end
    isnothing(case["time_step_s"]) || (simulation_settings["TimeStepDuration"] = case["time_step_s"])
    # A run that stops because Newton failed raises, rather than returning the steps it managed
    solver_settings = load_solver_settings(; from_default_set = "default")
    solver_settings["NonLinearSolver"]["ErrorOnIncomplete"] = true
    sim = Simulation(LithiumIonBattery(; model_settings), cell_parameters, protocol; simulation_settings, time_steps)
    return solve(sim; info_level = -1, include_initial_state = true, solver_settings)
end

# Warm-up, then REPEATS timed runs: (median, runs, first, output)
function timed(path, case, max_steps; ramp)
    local output
    first_s = 0.0
    times = Float64[]
    quietly() do
        first_s = @elapsed run_case(path, case, max_steps; ramp)
        for _ in 1:REPEATS
            push!(times, @elapsed (output = run_case(path, case, max_steps; ramp)))
        end
    end
    return times, first_s, output
end

# Steps the solver took, Newton cuts included; the report steps when the reports aren't there
function solver_steps(output, report_steps)
    try
        return sum(length(report[:ministeps]) for report in output.jutul_output[:reports])
    catch
        return report_steps
    end
end

function run_file(item)
    path = item["path"]
    try
        quietly(() -> load_cell_parameters(; from_bpx_file_path = path))
    catch e
        println("  cannot read: ", first_line(e))
        return Dict("read" => false, "error" => first_line(e))
    end
    if item["model"] != "DFN"
        reason = "BattMo.jl runs the DFN model only, and this file is made for $(item["declared_model"])."
        println("  not run: ", reason)
        return Dict("read" => true, "model" => item["model"], "not_run" => reason)
    end
    cases = Dict{String, Any}()
    for case in item["cases"]
        local times, first_s, output
        ramp = false
        try
            times, first_s, output = timed(path, case, item["max_steps"]; ramp)
        catch
            try
                ramp = true
                times, first_s, output = timed(path, case, item["max_steps"]; ramp)
            catch e
                cases[case["id"]] = Dict("status" => "failed", "error" => first_line(e))
                println("  ", case["id"], ": failed (", first_line(e), ")")
                continue
            end
        end
        series = output.time_series
        t = collect(Float64, series["Time"])
        current = collect(Float64, series["Current"])
        capacity = collect(Float64, series["CumulativeCapacity"])
        cases[case["id"]] = Dict(
            "status" => "ran", "median_s" => median_of(times), "runs_s" => times, "first_s" => first_s,
            "steps" => solver_steps(output, length(t) - 1), "current_ramp" => ramp, "t" => t,
            "voltage" => collect(Float64, series["Voltage"]), "current" => current, "capacity" => capacity,
        )
        println("  ", case["id"], ": ", round(median_of(times), digits = 3), " s, ", round(capacity[end], digits = 4), " Ah", ramp ? " (current ramp)" : "")
        flush(stdout)
    end
    return Dict("read" => true, "model" => "DFN", "cases" => cases)
end

function main(cases_path, out_path)
    items = BattMo.JSON.parsefile(cases_path)
    files = Dict{String, Any}()
    for item in items
        println(item["iri"])
        flush(stdout)
        files[item["iri"]] = run_file(item)
    end
    result = Dict(
        "battmo_version" => string(pkgversion(BattMo)), "julia" => string(VERSION),
        "import_s" => import_s, "repeats" => REPEATS, "files" => files,
    )
    open(io -> write(io, BattMo.JSON.json(result)), out_path, "w")
    return
end

main(ARGS[1], ARGS[2])
