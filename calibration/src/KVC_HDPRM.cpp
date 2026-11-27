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

    TString counter = "kvc";
    TString counter_upper = "KVC";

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

    Int_t num_ch = 8;
    // -- adc ----------
    TH1D *h_adc[5][num_ch]; // a,b,c,d,S
    // -- tdc ----------
    TH1D *h_tdc[num_ch];   // S

    for (Int_t i = 0; i < num_ch; i++ ) {
        h_adc[0][i] = get_h(f, Form("%s_ADC_seg%da", counter_upper.Data(), i), particle);
        h_adc[1][i] = get_h(f, Form("%s_ADC_seg%db", counter_upper.Data(), i), particle);
        h_adc[2][i] = get_h(f, Form("%s_ADC_seg%dc", counter_upper.Data(), i), particle);
        h_adc[3][i] = get_h(f, Form("%s_ADC_seg%dd", counter_upper.Data(), i), particle);
        h_adc[4][i] = get_h(f, Form("%s_ADC_seg%dS", counter_upper.Data(), i), particle);
        
        h_tdc[i]    = get_h(f, Form("%s_TDC_seg%dS", counter_upper.Data(), i), particle);
    }

    // -- set tdc range ----------
    TH1D *h_sum_tdc = (TH1D*)h_tdc[0]->Clone("h_sum_tdc");
    h_sum_tdc->Reset(); 
    for (Int_t i = 0; i < num_ch; i++) {
        h_sum_tdc->Add(h_tdc[i]);
    }
    ana_helper::set_tdc_search_range(h_sum_tdc);

    // +--------------+
    // | fit and plot |
    // +--------------+
    // -- prepare pdf -----
    Int_t nth_pad = 1;
    Int_t rows = 3, cols = 2;
    Int_t max_pads = rows * cols;
    TString img_base_dir = ana_helper::get_img_dir(OUTPUT_DIR, run_num);
    TString pdf_path = Form("%s/run%05d_%s_HDPRM%s.pdf", img_base_dir.Data(), run_num, counter_upper.Data(), output_suffix.Data());

    auto c_kvc = new TCanvas("kvc", "", 1500, 1200);
    c_kvc->Divide(cols, rows);
    c_kvc->Print(pdf_path + "["); // start
    
    std::vector<FitResult> tdc_res;
    std::vector<std::vector<FitResult>> adc_res(num_ch, std::vector<FitResult>());
    
    // suffix map for keys
    const std::vector<std::string> suffix = {"a", "b", "c", "d", "S"};

    nth_pad = 1;
    for (Int_t i = 0; i < num_ch; i++) {
        if (nth_pad > max_pads) {
            c_kvc->Print(pdf_path);
            c_kvc->Clear();
            c_kvc->Divide(cols, rows);
            nth_pad = 1;
        }

        // -- ADC Fit (4 channels) --
        for (Int_t j = 0; j < 5; j++) {
            if (nth_pad > max_pads) {
                c_kvc->Print(pdf_path);
                c_kvc->Clear();
                c_kvc->Divide(cols, rows);
                nth_pad = 1;
            }
            
            TString key = Form("kvc-%d-%s", i, suffix[j].c_str());
            conf.hdprm_pedestal_range_right = param::hdprm_params.count(key.Data()) ? param::hdprm_params.at(key.Data())[0] : 2048.0;

            const auto& fit_segs = param::kvc_sum_pedestal_fit_segs;
            Bool_t use_mode = (j == 4) && std::find(fit_segs.begin(), fit_segs.end(), i) == fit_segs.end();
            ana_helper::MipFitSettings pedestal_settings;
            const bool has_pedestal_settings = ana_helper::load_hdprm_fit_settings(
                "kvc", i, suffix[j], "pedestal", particle.Data(), pedestal_settings);
            FitResult aRes = has_pedestal_settings
                ? ana_helper::pedestal_fit(h_adc[j][i], c_kvc, nth_pad, &pedestal_settings)
                : (use_mode ? ana_helper::pedestal_mode(h_adc[j][i], c_kvc, nth_pad)
                            : ana_helper::pedestal_fit(h_adc[j][i], c_kvc, nth_pad));
            if (has_pedestal_settings) aRes.additional = {aRes.fit_valid ? 1.0 : 0.0};
            adc_res[i].push_back(aRes);
            nth_pad++;
        }

        // -- TDC Fit --
        ana_helper::MipFitSettings tdc_settings;
        const bool has_tdc_settings = ana_helper::load_hdprm_fit_settings(
            "kvc", i, "s", "tdc", particle.Data(), tdc_settings);
        FitResult tRes = ana_helper::kvc_tdc_fit(h_tdc[i], c_kvc, nth_pad,
            has_tdc_settings ? &tdc_settings : nullptr);
        tdc_res.push_back(tRes);
        nth_pad++;

    }
    c_kvc->Print(pdf_path);
    for (const TString component : {TString("S_offline"), TString("S_online"),
                                    TString("a"), TString("b"), TString("c"), TString("d")}) {
        std::vector<TString> names;
        for (Int_t segment = 0; segment < num_ch; ++segment)
            names.push_back(Form("KVC_Hit_Npe_seg%d%s", segment, component.Data()));
        ana_helper::append_cherenkov_npe_page(f, c_kvc, pdf_path, names, particle, 4, 2);
    }
    c_kvc->Print(pdf_path + "]"); // end
    delete c_kvc;

    // +-------+
    // | Write |
    // +-------+
    TTree* tree = new TTree("tree", "");
    Int_t ch;
    std::vector<Double_t> adc_p0_val;
    std::vector<Double_t> adc_p0_err; 
    std::vector<Double_t> tdc_p0_val; 
    std::vector<Double_t> tdc_p0_err;
    std::vector<Int_t> adc_p0_fit_status, adc_p0_fit_valid, adc_p0_fit_covariance_status;
    std::vector<std::string> adc_p0_fit_method;
    std::vector<Int_t> tdc_fit_status, tdc_fit_valid, tdc_fit_covariance_status;
    std::vector<std::string> tdc_fit_method;
    Int_t tdc_ok;

    tree->Branch("ch", &ch, "ch/I");
    tree->Branch("adc_p0_val", &adc_p0_val);
    tree->Branch("adc_p0_err", &adc_p0_err);
    tree->Branch("tdc_p0_val", &tdc_p0_val);
    tree->Branch("tdc_p0_err", &tdc_p0_err);
    tree->Branch("tdc_ok", &tdc_ok, "tdc_ok/I"); // 0: too few hits around the peak, not written
    tree->Branch("adc_p0_fit_status", &adc_p0_fit_status);
    tree->Branch("adc_p0_fit_valid", &adc_p0_fit_valid);
    tree->Branch("adc_p0_fit_method", &adc_p0_fit_method);
    tree->Branch("adc_p0_fit_covariance_status", &adc_p0_fit_covariance_status);
    tree->Branch("tdc_fit_status", &tdc_fit_status);
    tree->Branch("tdc_fit_valid", &tdc_fit_valid);
    tree->Branch("tdc_fit_method", &tdc_fit_method);
    tree->Branch("tdc_fit_covariance_status", &tdc_fit_covariance_status);
    
    for (Int_t i = 0; i < num_ch; i++) {
        ch = i;
        adc_p0_val.clear();
        adc_p0_err.clear();
        tdc_p0_val.clear();
        tdc_p0_err.clear();
        adc_p0_fit_status.clear(); adc_p0_fit_valid.clear(); adc_p0_fit_method.clear(); adc_p0_fit_covariance_status.clear();
        tdc_fit_status.clear(); tdc_fit_valid.clear(); tdc_fit_method.clear(); tdc_fit_covariance_status.clear();

        // -- pedestal (5 values) -----
        for(int j=0; j<5; ++j){
            adc_p0_val.push_back(adc_res[i][j].par[1]);
            adc_p0_err.push_back(adc_res[i][j].err[1]);
            adc_p0_fit_status.push_back(adc_res[i][j].migrad_stats);
            adc_p0_fit_valid.push_back(adc_res[i][j].fit_valid);
            adc_p0_fit_method.push_back(adc_res[i][j].fit_method);
            adc_p0_fit_covariance_status.push_back(adc_res[i][j].covariance_status);
        }

        // -- tdc (1 value) -----
        tdc_p0_val.push_back(tdc_res[i].par[1]);
        tdc_p0_err.push_back(tdc_res[i].err[1]);
        tdc_fit_status.push_back(tdc_res[i].migrad_stats);
        tdc_fit_valid.push_back(tdc_res[i].fit_valid);
        tdc_fit_method.push_back(tdc_res[i].fit_method);
        tdc_fit_covariance_status.push_back(tdc_res[i].covariance_status);
        tdc_ok = static_cast<Int_t>(tdc_res[i].additional.at(0));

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

    conf.detector = "kvc";
    analyze(path, particle);
    return 0;
}
