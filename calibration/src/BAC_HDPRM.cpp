// c++
#include <iostream>
#include <sys/stat.h>
#include <fstream>
#include <vector>
#include <random>
#include <algorithm>
#include <set>
#include <unordered_map>

// ROOT
#include <TFile.h>
#include <TTree.h>
#include <TTreeReader.h>
#include <TTreeReaderValue.h>
#include <TH1.h>
#include <TH2.h>
#include <TCanvas.h>
#include <TLegend.h>
#include <TStyle.h>
#include <TROOT.h>
#include <TApplication.h>
#include <TDatabasePDG.h>
#include <TParticle.h>

// Custom headers
#include "config.h"
#include "ana_helper.h"
#include "hodo_input.h"
#include "cherenkov_npe_qa.h"
#include "paths.h"
#include "params.h"

Config& conf = Config::getInstance();

// A narrow pedestal spike: the maximum below 300 ch stands at least bac_spike_min_contrast times
// above the mean of the bins 5-15 ch to its right.
Bool_t has_narrow_pedestal(TH1D *h) {
    Int_t b_hi = h->FindBin(param::bac_broad_pedestal_right), b_max = 1;
    for (Int_t b = 1; b <= b_hi; ++b) if (h->GetBinContent(b) > h->GetBinContent(b_max)) b_max = b;
    Double_t side = 0.0;
    for (Int_t b = b_max + 5; b <= b_max + 15; ++b) side += h->GetBinContent(b);
    side /= 11.0;
    return h->GetBinContent(b_max) >= param::bac_spike_min_contrast*std::max(side, 1.0);
}

//_____________________________________________________________________________
void
analyze(
    TString path,
    TString particle
)
{
    // +---------+
    // | setting |
    // +---------+
    gROOT->GetColor(kBlue)->SetRGB(0.12156862745098039, 0.4666666666666667, 0.7058823529411765);
    gROOT->GetColor(kOrange)->SetRGB(1.0, 0.4980392156862745, 0.054901960784313725);
    gROOT->GetColor(kGreen)->SetRGB(44.0/256, 160.0/256, 44.0/256);
    
    gStyle->SetOptStat(0);
    gStyle->SetLabelSize(0.06, "XY");
    gStyle->SetTitleSize(0.06, "x"); // x軸のタイトルサイズ
    gStyle->SetTitleSize(0.06, "y"); // y軸のタイトルサイズ
    gStyle->SetTitleFontSize(0.06);
    gStyle->SetPadLeftMargin(0.15);
    gStyle->SetPadBottomMargin(0.15);
    gROOT->GetColor(0)->SetAlpha(0.01);

    TString counter = "bac";
    TString counter_upper = "BAC";

    // +-----------+
    // | load file |
    // +-----------+
    auto *f = new TFile(path.Data());
    if (!f || f->IsZombie()) {
        std::cerr << "Error: Could not open file : " << path << std::endl;
        return;
    }
    TTreeReader reader("hodo", f);
    TTreeReaderValue<unsigned int> run_number(reader, "run_number");
    reader.SetEntry(0);
    Int_t run_num = *run_number;
    conf.run_num = run_num;

    // +--------------------------+
    // | prepare output root file |
    // +--------------------------+
    TString root_base_dir = ana_helper::get_root_dir(OUTPUT_DIR, run_num);
    TString output_suffix = (particle == "") ? "" : Form("_%s", particle.Data());
    TString output_path = Form("%s/run%05d_%s_HDPRM%s.root", root_base_dir.Data(), run_num, counter_upper.Data(), output_suffix.Data());
    if (std::ifstream(output_path.Data())) std::remove(output_path.Data());
    TFile* fout = new TFile(output_path.Data(), "RECREATE");

    // +-------------------+
    // | prepare histogram |
    // +-------------------+    
    // For Cherenkov, we prefer all-event histograms (no suffix) for pedestals
    auto get_h = [&](TFile* f, TString base_name, TString part) -> TH1D* {
        TH1D* h = (TH1D*)f->Get(base_name); // Try no-suffix first
        if (!h && hodo_input::all_histograms())
            throw std::runtime_error("Missing All histogram: " + std::string(base_name.Data()));
        if (!h && part != "") h = (TH1D*)f->Get(base_name + "_" + part);
        return h;
    };

    // -- adc ----------
    TH1D *h_adc[5]; // BAC seg0-3 U + Sum (seg4)
    for (Int_t i = 0; i < 5; i++ ) {
        h_adc[i] = get_h(f, Form("%s_ADC_seg%dU", counter_upper.Data(), i), particle);
    }
    // -- tdc ----------
    // BAC has only seg4U TDC (Sum)
    TH1D *h_tdc_sum = get_h(f, Form("%s_TDC_seg4U", counter_upper.Data()), particle);

    // -- set tdc range ----------
    TH1D *h_sum_tdc_calc = (TH1D*)h_tdc_sum->Clone("h_sum_tdc_calc");
    ana_helper::set_tdc_search_range(h_sum_tdc_calc);

    // +--------------+
    // | fit and plot |
    // +--------------+
    // -- prepare pdf -----
    Int_t nth_pad = 1;
    Int_t rows = 2, cols = 3;
    Int_t max_pads = rows * cols;
    TString img_base_dir = ana_helper::get_img_dir(OUTPUT_DIR, run_num);
    TString pdf_path = Form("%s/run%05d_%s_HDPRM%s.pdf", img_base_dir.Data(), run_num, counter_upper.Data(), output_suffix.Data());

    auto c_bac = new TCanvas("bac", "", 1500, 1200);
    c_bac->Divide(cols, rows);
    c_bac->Print(pdf_path + "["); // start
    
    // -- TDC fit (once) --
    FitResult tdc_res;
    c_bac->Clear();
    c_bac->Divide(cols, rows);
    ana_helper::MipFitSettings tdc_settings;
    const bool has_tdc_settings = ana_helper::load_hdprm_fit_settings("bac", 4, "u", "tdc", particle.Data(), tdc_settings);
    tdc_res = ana_helper::tdc_fit(h_tdc_sum, c_bac, 1,
        has_tdc_settings ? &tdc_settings : nullptr);
    c_bac->Print(pdf_path); // Print TDC page

    // -- ADC fit (loop) --
    std::vector<FitResult> adc_res;
    nth_pad = 1;
    c_bac->Clear();
    c_bac->Divide(cols, rows);

    for (Int_t i = 0; i < 5; i++) {
        if (nth_pad > max_pads) {
            c_bac->Print(pdf_path);
            c_bac->Clear();
            c_bac->Divide(cols, rows);
            nth_pad = 1;
        }

        FitResult result;
        TString key = (i < 4) ? Form("bac-%d-u", i) : "bac-sum";
        conf.hdprm_pedestal_range_right = param::hdprm_params.count(key.Data()) ? param::hdprm_params.at(key.Data())[0] : 120.0;

        const auto& broad_segs = param::bac_broad_pedestal_segs;
        Bool_t may_be_broad = std::find(broad_segs.begin(), broad_segs.end(), i) != broad_segs.end();
        ana_helper::MipFitSettings pedestal_settings;
        const bool has_pedestal_settings = ana_helper::load_hdprm_fit_settings(
            "bac", i, "u", "pedestal", particle.Data(), pedestal_settings);
        if (has_pedestal_settings) {
            result = ana_helper::pedestal_fit(h_adc[i], c_bac, nth_pad, &pedestal_settings);
            const Bool_t at_edge = may_be_broad
                && result.par[1] > param::bac_broad_pedestal_right - 10.0;
            result.additional = {result.fit_valid && !at_edge ? 1.0 : 0.0};
        } else if (may_be_broad && !has_narrow_pedestal(h_adc[i])) {
            conf.hdprm_pedestal_range_right = param::bac_broad_pedestal_right;
            result = ana_helper::pedestal_mode(h_adc[i], c_bac, nth_pad);
            Bool_t at_edge = result.par[1] > param::bac_broad_pedestal_right - 10.0;
            result.additional = {at_edge ? 0.0 : 1.0};
        } else {
            result = ana_helper::pedestal_fit(h_adc[i], c_bac, nth_pad);
            result.additional = {1.0};
        }
        adc_res.push_back(result);
        nth_pad++;
    }
    const auto& win = param::bac_tdc_window;
    Int_t tdc_ok = (tdc_res.par[1] >= win[0] && tdc_res.par[1] <= win[1]
        && (!has_tdc_settings || tdc_res.fit_valid)) ? 1 : 0;
    c_bac->Print(pdf_path);
    ana_helper::append_cherenkov_npe_page(f, c_bac, pdf_path,
        {"BAC_Hit_Npe_offline_sum", "BAC_Hit_Npe_seg4S_online"}, particle, 2, 1);
    c_bac->Print(pdf_path + "]"); // end
    delete c_bac;

    // +-------+
    // | Write |
    // +-------+
    TTree* tree = new TTree("tree", "");
    Int_t ch;
    std::vector<Double_t> adc_p0_val;
    std::vector<Double_t> adc_p0_err; 
    std::vector<Double_t> tdc_p0_val; 
    std::vector<Double_t> tdc_p0_err;
    std::vector<Int_t> tdc_fit_status, tdc_fit_valid, tdc_fit_covariance_status;
    std::vector<std::string> tdc_fit_method;
    std::vector<Int_t> adc_ped_fit_status, adc_ped_fit_valid, adc_ped_fit_covariance_status;
    std::vector<std::string> adc_ped_fit_method;
    Int_t adc_ok;

    tree->Branch("ch", &ch, "ch/I");
    tree->Branch("adc_p0_val", &adc_p0_val);
    tree->Branch("adc_p0_err", &adc_p0_err);
    tree->Branch("tdc_p0_val", &tdc_p0_val);
    tree->Branch("tdc_p0_err", &tdc_p0_err);
    tree->Branch("tdc_fit_status", &tdc_fit_status);
    tree->Branch("tdc_fit_valid", &tdc_fit_valid);
    tree->Branch("tdc_fit_method", &tdc_fit_method);
    tree->Branch("tdc_fit_covariance_status", &tdc_fit_covariance_status);
    tree->Branch("adc_ped_fit_status", &adc_ped_fit_status);
    tree->Branch("adc_ped_fit_valid", &adc_ped_fit_valid);
    tree->Branch("adc_ped_fit_method", &adc_ped_fit_method);
    tree->Branch("adc_ped_fit_covariance_status", &adc_ped_fit_covariance_status);
    tree->Branch("adc_ok", &adc_ok, "adc_ok/I"); // 0: broad pedestal hidden by the signal, not written
    tree->Branch("tdc_ok", &tdc_ok, "tdc_ok/I"); // 0: offset outside params.h bac_tdc_window, not written
    
    for (Int_t i = 0; i < 5; i++) {
        ch = i;
        adc_p0_val.clear();
        adc_p0_err.clear();
        tdc_p0_val.clear();
        tdc_p0_err.clear();
        tdc_fit_status.clear(); tdc_fit_valid.clear(); tdc_fit_method.clear(); tdc_fit_covariance_status.clear();
        adc_ped_fit_status.clear(); adc_ped_fit_valid.clear(); adc_ped_fit_method.clear(); adc_ped_fit_covariance_status.clear();

        // -- pedestal -----
        adc_p0_val.push_back(adc_res[i].par[1]);
        adc_p0_err.push_back(adc_res[i].err[1]);
        adc_ok = static_cast<Int_t>(adc_res[i].additional.at(0));
        adc_ped_fit_status.push_back(adc_res[i].migrad_stats);
        adc_ped_fit_valid.push_back(adc_res[i].fit_valid);
        adc_ped_fit_method.push_back(adc_res[i].fit_method);
        adc_ped_fit_covariance_status.push_back(adc_res[i].covariance_status);

        // -- tdc (common) -----
        // BAC TDC is essentially the sum (seg 4). 
        // We fill it for all segments including segment 4.
        tdc_p0_val.push_back(tdc_res.par[1]);
        tdc_p0_err.push_back(tdc_res.err[1]);
        tdc_fit_status.push_back(tdc_res.migrad_stats);
        tdc_fit_valid.push_back(tdc_res.fit_valid);
        tdc_fit_method.push_back(tdc_res.fit_method);
        tdc_fit_covariance_status.push_back(tdc_res.covariance_status);

        tree->Fill();
    }
    
    fout->cd();
    tree->Write();
    hodo_input::write_metadata(fout, particle);
    fout->Close(); 
}

Int_t main(int argc, char** argv) {
    // -- check argments -----
    if (argc < 3) {
        std::cerr << "Usage: " << argv[0] << " <root file path> <particle>" << std::endl;
        return 1;
    }
    TString path = argv[1];
    TString particle = argv[2];
    if (particle != "Pi" && particle != "K") {
        std::cerr << "Error: Unexpected particle name: " << particle << std::endl;
        return 1;
    }

    conf.detector = "bac";
    analyze(path, particle);
    return 0;
}
