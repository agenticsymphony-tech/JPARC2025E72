#include <algorithm>
#include <cmath>
#include <cctype>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#include <TApplication.h>
#include <TCanvas.h>
#include <TFile.h>
#include <TH1D.h>
#include <TROOT.h>
#include <TStyle.h>
#include <TTree.h>

#include "ana_helper.h"
#include "config.h"
#include "hodo_input.h"
#include "params.h"

namespace {
struct Request {
    std::string detector;
    std::string particle;
    int segment = -1;
    std::string side;
    std::string quantity;
};

struct Preview {
    FitResult result;
    ana_helper::MipFitState state;
    std::array<double, 4> fallback_parameters{{1., 0., 1., 0.}};
    double fallback_lower = 0.;
    double fallback_upper = 1.;
    int rebin = 1;
    bool curve_only = false;
    bool state_available = false;
};

std::string lower(std::string value) {
    std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) {
        return static_cast<char>(std::tolower(c));
    });
    return value;
}

std::string upper(std::string value) {
    std::transform(value.begin(), value.end(), value.begin(), [](unsigned char c) {
        return static_cast<char>(std::toupper(c));
    });
    return value;
}

bool valid_side(const std::string& side) {
    return side == "U" || side == "D" || side == "A" || side == "B" || side == "C" || side == "S";
}

void validate_request(const Request& request) {
    const auto& det = request.detector;
    const auto& side = request.side;
    const auto& quantity = request.quantity;
    if (request.particle != "Pi" && request.particle != "K")
        throw std::runtime_error("particle must be Pi or K");
    if (!valid_side(side)) throw std::runtime_error("side must be U, D, A, B, C, or S");
    if (quantity != "mip" && quantity != "pedestal" && quantity != "tdc" && quantity != "tot")
        throw std::runtime_error("quantity must be mip, pedestal, tdc, or tot");

    int maximum_segment = -1;
    bool supported = false;
    if (det == "bht") {
        maximum_segment = 62;
        supported = (side == "U" || side == "D") && (quantity == "tdc" || quantity == "tot");
    } else if (det == "bh2") {
        maximum_segment = 14;
        supported = (side == "U" || side == "D") && (quantity == "tdc" || quantity == "mip");
    } else if (det == "bac") {
        maximum_segment = 4;
        supported = side == "U" && ((quantity == "pedestal") || (quantity == "tdc" && request.segment == 4));
    } else if (det == "kvc") {
        maximum_segment = 7;
        supported = ((side == "A" || side == "B" || side == "C" || side == "D" || side == "S") && quantity == "pedestal")
            || (side == "S" && quantity == "tdc");
    } else if (det == "t1") {
        maximum_segment = 0;
        supported = side == "U" && (quantity == "tdc" || quantity == "mip");
    } else if (det == "cvc") {
        maximum_segment = 7;
        supported = (side == "U" || side == "D") && (quantity == "tdc" || quantity == "mip");
    } else if (det == "sfv") {
        maximum_segment = 0;
        supported = side == "U" && quantity == "tdc";
    } else if (det == "sac3") {
        maximum_segment = 0;
        supported = side == "U" && (quantity == "tdc" || quantity == "mip");
    } else {
        throw std::runtime_error("unsupported detector: " + det);
    }
    if (request.segment < 0 || request.segment > maximum_segment)
        throw std::runtime_error("segment is outside the detector range");
    if (!supported) throw std::runtime_error("detector/side/quantity combination is unsupported");
}

std::string histogram_side(const Request& request) {
    if (request.detector == "kvc") {
        if (request.side == "A") return "a";
        if (request.side == "B") return "b";
        if (request.side == "C") return "c";
        if (request.side == "D") return "d";
        return "S";
    }
    return request.side;
}

std::string histogram_name(const Request& request, const std::string& suffix) {
    const std::string det = upper(request.detector);
    const std::string side = histogram_side(request);
    if (request.detector == "bht") {
        if (request.quantity == "tdc") return det + "_TDC_seg" + std::to_string(request.segment) + side + suffix;
        return det + "_Hit_TOT_seg" + std::to_string(request.segment) + side + suffix;
    }
    if (request.quantity == "tdc") return det + "_TDC_seg" + std::to_string(request.segment) + side + suffix;
    return det + "_ADC_seg" + std::to_string(request.segment) + side + suffix;
}

std::string resolve_histogram_name(TFile& input, const Request& request) {
    const bool cherenkov = request.detector == "bac" || request.detector == "kvc";
    const bool dedicated_particle_hist = request.detector == "sac3" || request.detector == "sfv";
    const std::string all_name = histogram_name(request, "");
    if (cherenkov && input.Get(all_name.c_str())) return all_name;
    if (cherenkov && hodo_input::all_histograms())
        throw std::runtime_error("missing All histogram: " + all_name);

    const std::string suffix = dedicated_particle_hist
        ? "_" + request.particle
        : hodo_input::histogram_suffix(request.particle).Data();
    const std::string preferred_name = histogram_name(request, suffix);
    if (input.Get(preferred_name.c_str())) return preferred_name;
    if (hodo_input::all_histograms() && !dedicated_particle_hist)
        throw std::runtime_error("missing All histogram: " + preferred_name);

    const std::string particle_name = histogram_name(request, "_" + request.particle);
    if (particle_name != preferred_name && input.Get(particle_name.c_str())) return particle_name;
    throw std::runtime_error("missing input histogram: " + preferred_name);
}

TH1D* get_histogram(TFile& input, const Request& request) {
    const std::string name = resolve_histogram_name(input, request);
    auto* input_histogram = dynamic_cast<TH1D*>(input.Get(name.c_str()));
    if (!input_histogram) throw std::runtime_error("missing input histogram: " + name);
    auto* clone = dynamic_cast<TH1D*>(input_histogram->Clone((name + "_preview").c_str()));
    if (!clone) throw std::runtime_error("failed to clone histogram: " + name);
    clone->SetDirectory(nullptr);
    return clone;
}

TH1D* get_named_clone(TFile& input, const std::string& name) {
    auto* source = dynamic_cast<TH1D*>(input.Get(name.c_str()));
    if (!source) throw std::runtime_error("missing TDC search-range histogram: " + name);
    auto* clone = dynamic_cast<TH1D*>(source->Clone((name + "_range_preview").c_str()));
    if (!clone) throw std::runtime_error("failed to clone TDC range histogram: " + name);
    clone->SetDirectory(nullptr);
    return clone;
}

void set_production_tdc_range(TFile& input, const Request& request) {
    std::vector<std::string> bases;
    const std::string detector = upper(request.detector);
    if (request.detector == "bht" || request.detector == "bh2" || request.detector == "cvc") {
        int count = request.detector == "bht" ? 63 : (request.detector == "bh2" ? 15 : 8);
        for (int segment = 0; segment < count; ++segment) {
            bases.push_back(detector + "_TDC_seg" + std::to_string(segment) + "U");
            bases.push_back(detector + "_TDC_seg" + std::to_string(segment) + "D");
        }
    } else if (request.detector == "kvc") {
        for (int segment = 0; segment < 8; ++segment)
            bases.push_back("KVC_TDC_seg" + std::to_string(segment) + "S");
    } else if (request.detector == "bac") {
        bases.push_back("BAC_TDC_seg4U");
    } else if (request.detector == "t1") {
        bases.push_back("T1_TDC_seg0U");
    } else if (request.detector == "sfv") {
        bases.push_back("SFV_TDC_seg0U_" + request.particle);
    } else if (request.detector == "sac3") {
        bases.push_back("SAC3_TDC_seg0U_" + request.particle);
    }
    const bool cherenkov = request.detector == "bac" || request.detector == "kvc";
    const bool dedicated_particle_hist = request.detector == "sac3" || request.detector == "sfv";
    std::vector<std::string> names;
    names.reserve(bases.size());
    for (const auto& base : bases) {
        std::string name = base;
        if (cherenkov) {
            if (!input.Get(name.c_str())) {
                if (hodo_input::all_histograms())
                    throw std::runtime_error("missing All histogram: " + name);
                name += "_" + request.particle;
            }
        } else {
            const std::string suffix = dedicated_particle_hist
                ? "_" + request.particle
                : hodo_input::histogram_suffix(request.particle).Data();
            name += suffix;
            if (!input.Get(name.c_str()) && !hodo_input::all_histograms() && !dedicated_particle_hist) {
                const std::string particle_name = base + "_" + request.particle;
                if (particle_name != name && input.Get(particle_name.c_str())) name = particle_name;
            }
        }
        if (!input.Get(name.c_str())) throw std::runtime_error("missing TDC search-range histogram: " + name);
        names.push_back(name);
    }
    auto* sum = get_named_clone(input, names.front());
    sum->Reset();
    for (const auto& name : names) sum->Add(dynamic_cast<TH1D*>(input.Get(name.c_str())));
    if (request.detector == "bht") {
        auto* rebinned = dynamic_cast<TH1D*>(sum->Rebin(10, "preview_tdc_range_rebinned"));
        if (!rebinned) throw std::runtime_error("failed to rebin BHT TDC sum");
        rebinned->SetDirectory(nullptr);
        delete sum;
        sum = rebinned;
    }
    Config::getInstance().detector = request.detector.c_str();
    ana_helper::set_tdc_search_range(sum);
    delete sum;
}

bool narrow_bac_pedestal(TH1D* histogram) {
    int maximum_bin = 1;
    const int high_bin = histogram->FindBin(param::bac_broad_pedestal_right);
    for (int bin = 1; bin <= high_bin; ++bin)
        if (histogram->GetBinContent(bin) > histogram->GetBinContent(maximum_bin)) maximum_bin = bin;
    double side = 0.;
    for (int bin = maximum_bin+5; bin <= maximum_bin+15; ++bin) side += histogram->GetBinContent(bin);
    side /= 11.;
    return histogram->GetBinContent(maximum_bin)
        >= param::bac_spike_min_contrast*std::max(side, 1.);
}

bool read_settings(const std::string& path, const Request& request, ana_helper::MipFitSettings& settings) {
    if (!path.empty())
        return ana_helper::read_hdprm_fit_settings(path, request.detector, request.segment,
            lower(histogram_side(request)), request.quantity, request.particle, settings);
    return ana_helper::load_hdprm_fit_settings(request.detector, request.segment,
        lower(histogram_side(request)), request.quantity, request.particle, settings);
}

void prepare_mip_context(TFile& input, const Request& request) {
    auto& config = Config::getInstance();
    config.hdprm_typical_value = FitResult{};
    int reference_segment = -1;
    int rebin = 1;
    if (request.detector == "bh2") { reference_segment = 6; rebin = 2; }
    if (request.detector == "cvc") reference_segment = 3;
    if (reference_segment < 0) return;
    Request reference = request;
    reference.segment = reference_segment;
    reference.side = "U";
    reference.quantity = "mip";
    auto* histogram = get_histogram(input, reference);
    const std::string parameter_key = request.detector + "-" + std::to_string(reference_segment) + "-u";
    auto parameter = param::hdprm_params.find(parameter_key);
    config.hdprm_mip_range_left = ana_helper::hdprm_mip_left_override(parameter_key,
        parameter == param::hdprm_params.end() ? -1. : parameter->second[0]);
    TCanvas canvas("preview_mip_context", "", 500, 400);
    config.hdprm_typical_value = ana_helper::adc_fit(histogram, &canvas, 1, rebin);
    delete histogram;
}

Preview run_preview(TFile& input, const Request& request, const std::string& settings_path) {
    validate_request(request);
    auto& config = Config::getInstance();
    config.detector = request.detector.c_str();
    config.hdprm_typical_value = FitResult{};
    if (request.quantity == "tdc") set_production_tdc_range(input, request);
    auto* histogram = get_histogram(input, request);
    TCanvas canvas("preview", "", 700, 500);
    ana_helper::MipFitSettings settings;
    const bool has_settings = read_settings(settings_path, request, settings);
    Preview preview;
    preview.rebin = request.quantity == "mip" && request.detector == "bh2" ? 2 : 1;
    preview.fallback_lower = has_settings ? settings.lower : histogram->GetXaxis()->GetXmin();
    preview.fallback_upper = has_settings ? settings.upper : histogram->GetXaxis()->GetXmax();
    preview.fallback_parameters = has_settings ? settings.parameters : std::array<double, 4>{{
        std::max(1., histogram->Integral()),
        histogram->GetBinCenter(histogram->GetMaximumBin()),
        std::max(histogram->GetBinWidth(1), histogram->GetRMS()),
        0.}};
    preview.state.parameters = preview.fallback_parameters;
    preview.state.lower = preview.fallback_lower;
    preview.state.upper = preview.fallback_upper;
    preview.state.function = has_settings ? settings.function : "gaussian";
    if (request.quantity == "tdc") {
        preview.result = request.detector == "kvc"
            ? ana_helper::kvc_tdc_fit(histogram, &canvas, 1,
                has_settings ? &settings : nullptr, &preview.state)
            : ana_helper::tdc_fit(histogram, &canvas, 1,
                has_settings ? &settings : nullptr, &preview.state);
        preview.state_available = true;
    } else if (request.quantity == "mip") {
        prepare_mip_context(input, request);
        const std::string parameter_key = request.detector + "-" + std::to_string(request.segment)
            + "-" + lower(histogram_side(request));
        auto parameter = param::hdprm_params.find(parameter_key);
        config.hdprm_mip_range_left = ana_helper::hdprm_mip_left_override(parameter_key,
            parameter == param::hdprm_params.end() ? -1. : parameter->second[0]);
        const int rebin = request.detector == "bh2" ? 2 : 1;
        if (has_settings) {
            preview.result = ana_helper::adc_fit(histogram, &canvas, 1, rebin, &settings, &preview.state);
        } else if (request.detector == "bh2") {
            preview.result = ana_helper::adc_fit(histogram, &canvas, 1, rebin, nullptr, &preview.state);
        } else {
            preview.result = ana_helper::adc_fit(histogram, &canvas, 1, rebin, nullptr, nullptr, &preview.state);
        }
        preview.state_available = true;
    } else if (request.quantity == "pedestal") {
        if (request.detector == "bac") {
            const std::string pedestal_key = request.segment < 4
                ? "bac-" + std::to_string(request.segment) + "-u" : "bac-sum";
            auto pedestal_parameter = param::hdprm_params.find(pedestal_key);
            config.hdprm_pedestal_range_right = pedestal_parameter == param::hdprm_params.end()
                ? 120. : pedestal_parameter->second[0];
            const bool broad = std::find(param::bac_broad_pedestal_segs.begin(),
                param::bac_broad_pedestal_segs.end(), request.segment) != param::bac_broad_pedestal_segs.end();
            if (broad && !narrow_bac_pedestal(histogram) && !has_settings) {
                config.hdprm_pedestal_range_right = param::bac_broad_pedestal_right;
                preview.result = ana_helper::pedestal_mode(histogram, &canvas, 1);
                const bool at_edge = preview.result.par[1] > param::bac_broad_pedestal_right - 10.0;
                preview.result.additional = {at_edge ? 0.0 : 1.0};
            } else {
                preview.result = ana_helper::pedestal_fit(histogram, &canvas, 1,
                    has_settings ? &settings : nullptr, &preview.state);
                if (!has_settings) preview.result.additional = {1.0};
                preview.state_available = true;
            }
        } else {
            const std::string pedestal_key = request.detector + "-" + std::to_string(request.segment)
                + "-" + histogram_side(request);
            auto pedestal_parameter = param::hdprm_params.find(pedestal_key);
            config.hdprm_pedestal_range_right = pedestal_parameter == param::hdprm_params.end()
                ? 2048. : pedestal_parameter->second[0];
            const bool sum_channel = request.detector == "kvc" && request.side == "S";
            const bool use_mode = sum_channel
                && std::find(param::kvc_sum_pedestal_fit_segs.begin(), param::kvc_sum_pedestal_fit_segs.end(),
                    request.segment) == param::kvc_sum_pedestal_fit_segs.end();
            if (use_mode && !has_settings) preview.result = ana_helper::pedestal_mode(histogram, &canvas, 1);
            else {
                preview.result = ana_helper::pedestal_fit(histogram, &canvas, 1,
                    has_settings ? &settings : nullptr, &preview.state);
                preview.state_available = true;
            }
        }
    } else {
        preview.result = ana_helper::bht_tot_fit(histogram, &canvas, 1,
            has_settings ? &settings : nullptr, &preview.state);
        preview.state_available = true;
    }
    if (!preview.state_available) {
        preview.state.parameters = std::array<double, 4>{{preview.result.par.empty() ? 0. : preview.result.par[0],
            preview.result.par.size() > 1 ? preview.result.par[1] : 0.,
            preview.result.par.size() > 2 ? preview.result.par[2] : 0., 0.}};
        preview.state.lower = histogram->GetXaxis()->GetXmin();
        preview.state.upper = histogram->GetXaxis()->GetXmax();
        preview.state.function = preview.result.fit_method;
        preview.state.status = preview.result.migrad_stats;
        preview.state.covariance = preview.result.covariance_status;
        preview.state.ndf = preview.result.ndf;
        preview.state.chi_square = preview.result.chi_square;
        preview.state.success = preview.result.fit_valid;
        preview.state_available = true;
    }
    delete histogram;
    return preview;
}

double finite_or_zero(double value) {
    return std::isfinite(value) ? value : 0.;
}

void write_curve(std::ostream& out, const ana_helper::MipFitState& state, int parameter_count) {
    out << "[";
    if (state.function == "gaussian" || state.function == "landau") {
        const int count = 100;
        const double span = state.upper - state.lower;
        for (int i = 0; i < count; ++i) {
            if (i) out << ",";
            const double x = state.lower + span*i/(count-1.);
            const double y = state.function == "landau"
                ? state.parameters[0]*TMath::Landau(x, state.parameters[1], state.parameters[2], true) + state.parameters[3]
                : state.parameters[0]*TMath::Gaus(x, state.parameters[1], state.parameters[2], true)
                    + (parameter_count == 4 ? state.parameters[3] : 0.);
            out << "[" << finite_or_zero(x) << "," << finite_or_zero(y) << "]";
        }
    }
    out << "]";
}

void write_json(const std::string& path, const Preview& preview, int parameter_count) {
    std::ofstream out(path);
    if (!out) throw std::runtime_error("cannot write JSON output: " + path);
    const auto& state = preview.state;
    bool success = preview.result.fit_valid
        && (preview.result.additional.empty() || preview.result.additional[0] > 0.)
        && std::isfinite(state.lower) && std::isfinite(state.upper) && state.lower < state.upper;
    for (int i = 0; i < parameter_count; ++i) success = success && std::isfinite(state.parameters[i]);
    const auto& stats = state.statistics;
    const bool statistics_finite = std::isfinite(stats.window_lower) && std::isfinite(stats.window_upper)
        && std::isfinite(stats.lower) && std::isfinite(stats.upper) && std::isfinite(stats.mean)
        && std::isfinite(stats.median) && std::isfinite(stats.window_median) && std::isfinite(stats.entries)
        && std::isfinite(stats.selected_entries) && std::isfinite(stats.error);
    const bool statistics_valid = stats.valid && statistics_finite;
    const auto& parameters = success ? state.parameters : preview.fallback_parameters;
    const double lower = success ? state.lower : preview.fallback_lower;
    const double upper = success ? state.upper : preview.fallback_upper;
    const std::string function = (state.function == "gaussian" || state.function == "landau"
        || state.function == "mean" || state.function == "mode" || state.function == "moments"
        || state.function == "seed_fallback") ? state.function : "gaussian";
    const bool fit_performed = !preview.curve_only && (function == "gaussian" || function == "landau");
    const bool low_statistics = function == "moments" || function == "seed_fallback";
    out << std::setprecision(17) << "{\n  \"parameters\":[";
    for (int i = 0; i < parameter_count; ++i) {
        if (i) out << ",";
        out << finite_or_zero(parameters[i]);
    }
    out << "],\n  \"range\":[" << finite_or_zero(lower) << "," << finite_or_zero(upper) << "],\n"
        << "  \"rebin\":" << preview.rebin << ",\n"
        << "  \"function\":\"" << function << "\",\n"
        << "  \"method\":\"" << function << "\",\n"
        << "  \"fit_performed\":" << (fit_performed ? "true" : "false") << ",\n"
        << "  \"low_statistics\":" << (low_statistics ? "true" : "false") << ",\n"
        << "  \"status\":" << state.status << ",\n"
        << "  \"covariance\":" << state.covariance << ",\n"
        << "  \"ndf\":" << state.ndf << ",\n"
        << "  \"rejection_reason\":\"" << state.rejection_reason << "\",\n"
        << "  \"success\":" << (success ? "true" : "false") << ",\n"
        << "  \"curve\":";
    if (!success || function == "mean" || function == "mode" || function == "moments" || function == "seed_fallback") {
        out << "[]";
    } else {
        ana_helper::MipFitState curve_state = state;
        curve_state.parameters = parameters;
        curve_state.lower = lower;
        curve_state.upper = upper;
        write_curve(out, curve_state, parameter_count);
    }
    out << ",\n  \"statistics\":{\"valid\":" << (statistics_valid ? "true" : "false")
        << ",\"window\":[" << finite_or_zero(stats.window_lower) << "," << finite_or_zero(stats.window_upper)
        << "],\"range\":[" << finite_or_zero(stats.lower) << "," << finite_or_zero(stats.upper)
        << "],\"mean\":" << finite_or_zero(stats.mean) << ",\"median\":" << finite_or_zero(stats.median)
        << ",\"window_median\":" << finite_or_zero(stats.window_median)
        << ",\"entries\":" << finite_or_zero(stats.entries)
        << ",\"selected_entries\":" << finite_or_zero(stats.selected_entries)
        << ",\"error\":" << finite_or_zero(stats.error) << "}\n}\n";
    if (!out) throw std::runtime_error("failed while writing JSON output: " + path);
}
std::vector<std::string> split(const std::string& value, char delimiter) {
    std::vector<std::string> result;
    std::string item;
    for (char c : value) {
        if (c == delimiter) { result.push_back(item); item.clear(); }
        else item.push_back(c);
    }
    result.push_back(item);
    return result;
}

int run_curve(const std::string& settings_path, const std::string& full_key,
              const std::string& output_path, const std::string& quantity) {
    const auto colon = full_key.find(':');
    if (colon == std::string::npos) throw std::runtime_error("curve key must be key:particle");
    const auto parts = split(full_key.substr(0, colon), '-');
    if (parts.size() != 4) throw std::runtime_error("curve key must be detector-segment-side-quantity:particle");
    if (parts[3] != quantity) throw std::runtime_error("curve quantity does not match key");
    Request request{parts[0], full_key.substr(colon+1), std::stoi(parts[1]), upper(parts[2]), quantity};
    validate_request(request);
    ana_helper::MipFitSettings settings;
    if (!ana_helper::read_hdprm_fit_settings(settings_path, request.detector, request.segment,
            lower(histogram_side(request)), request.quantity, request.particle, settings))
        throw std::runtime_error("fit key not found in settings file: " + full_key);
    Preview preview;
    preview.curve_only = true;
    preview.state.parameters = settings.parameters;
    preview.state.lower = settings.lower;
    preview.state.upper = settings.upper;
    preview.state.function = settings.function;
    preview.state.status = -1;
    preview.state.covariance = -1;
    preview.state.success = true;
    preview.state_available = true;
    preview.result.fit_valid = true;
    preview.result.fit_method = settings.function;
    write_json(output_path, preview, quantity == "tdc" ? 3 : 4);
    return 0;
}

} // namespace

int main(int argc, char** argv) {
    try {
        gROOT->SetBatch(kTRUE);
        if (argc == 6 && std::string(argv[1]) == "--curve")
            return run_curve(argv[2], argv[3], argv[4], argv[5]);
        if (argc != 8 && argc != 9) {
            std::cerr << "Usage: HODO_FIT_PREVIEW <inputROOT> <Pi|K> <DET> <seg> <side> <quantity> <outputJSON> [settingsTXT]\n"
                      << "       HODO_FIT_PREVIEW --curve <settingsTXT> <key:particle> <outputJSON> <quantity>\n";
            return 2;
        }
        Request request{lower(argv[3]), argv[2], std::stoi(argv[4]), upper(argv[5]), argv[6]};
        validate_request(request);
        std::unique_ptr<TFile> input(TFile::Open(argv[1], "READ"));
        if (!input || input->IsZombie()) throw std::runtime_error("cannot open input ROOT file");
        auto* tree = dynamic_cast<TTree*>(input->Get("hodo"));
        if (!tree || tree->GetEntries() <= 0) throw std::runtime_error("input ROOT has no nonempty hodo tree");
        UInt_t run_number = 0;
        if (!tree->GetBranch("run_number")) throw std::runtime_error("hodo tree has no run_number branch");
        tree->SetBranchAddress("run_number", &run_number);
        tree->GetEntry(0);
        Config::getInstance().run_num = static_cast<Int_t>(run_number);
        const std::string settings_path = argc == 9 ? argv[8] : "";
        Preview preview = run_preview(*input, request, settings_path);
        write_json(argv[7], preview, request.quantity == "tdc" ? 3 : 4);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "HODO_FIT_PREVIEW: " << error.what() << "\n";
        return 2;
    }
}
