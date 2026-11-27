// c++
#include <iostream>
#include <sys/stat.h>
#include <fstream>
#include <vector>
#include <random>
#include <algorithm>
#include <set>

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
#include "paths.h"
#include "params.h"

Config& conf = Config::getInstance();

void analyze(TString path, TString particle){
    const TString input_suffix = hodo_input::histogram_suffix(particle);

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
    TString output_path = Form("%s/run%05d_T1_HDPRM_%s.root", root_base_dir.Data(), run_num, particle.Data());
    if (std::ifstream(output_path.Data())) std::remove(output_path.Data());
    TFile* fout = new TFile(output_path.Data(), "RECREATE");

    // +-------------------+
    // | prepare histogram |
    // +-------------------+    
    // -- tdc ----------
    TH1D *h_t1_tdc[1][conf.num_of_ch.at("t1")];
    for (Int_t i = 0; i < conf.num_of_ch.at("t1"); i++ ) h_t1_tdc[0][i] = (TH1D*)f->Get(Form("T1_TDC_seg%dU%s", i, input_suffix.Data()));
    // -- adc ----------
    TH1D *h_t1_adc[1][conf.num_of_ch.at("t1")];
    for (Int_t i = 0; i < conf.num_of_ch.at("t1"); i++ ) h_t1_adc[0][i] = (TH1D*)f->Get(Form("T1_ADC_seg%dU%s", i, input_suffix.Data()));

    // -- set tdc range ----------
    TH1D *h_sum_tdc = (TH1D*)h_t1_tdc[0][0]->Clone("h_sum_tdc");
    h_sum_tdc->Reset(); 
    for (Int_t i = 0; i < conf.num_of_ch.at("t1"); i++) {
        h_sum_tdc->Add(h_t1_tdc[0][i]);
    }
    ana_helper::set_tdc_search_range(h_sum_tdc);

    // +--------------+
    // | fit and plot |
    // +--------------+
    // -- prepare pdf -----
    Int_t nth_pad = 1;
    Int_t rows = 2, cols = 2;
    Int_t max_pads = rows * cols;
    TString img_base_dir = ana_helper::get_img_dir(OUTPUT_DIR, run_num);
    TString pdf_path = Form("%s/run%05d_T1_HDPRM_%s.pdf", img_base_dir.Data(), run_num, particle.Data());

    // -- container -----
    std::vector<FitResult> adc_up;
    std::vector<FitResult> tdc_up;

    auto c_t1 = new TCanvas("t1", "", 1500, 1200);
    c_t1->Divide(cols, rows);
    c_t1->Print(pdf_path + "["); // start
    nth_pad = 1;
    for (Int_t i = 0; i < conf.num_of_ch.at("t1"); i++) {
        if (nth_pad > max_pads) {
            c_t1->Print(pdf_path);
            c_t1->Clear();
            c_t1->Divide(cols, rows);
            nth_pad = 1;
        }

        FitResult result;
        TString key;
        // -- UP -----
        ana_helper::MipFitSettings tdc_settings;
        const bool has_tdc_settings = ana_helper::load_hdprm_fit_settings("t1", i, "u", "tdc", particle.Data(), tdc_settings);
        result = ana_helper::tdc_fit(h_t1_tdc[0][i], c_t1, nth_pad,
            has_tdc_settings ? &tdc_settings : nullptr);
        tdc_up.push_back(result);
        nth_pad++;

        key = Form("t1-%d-u", i);
        conf.hdprm_mip_range_left = ana_helper::hdprm_mip_left_override(
            key.Data(),
            param::hdprm_params.count(key.Data()) ? param::hdprm_params.at(key.Data())[0] : -1.0);
        ana_helper::MipFitSettings mip_settings;
        const bool has_mip_settings = ana_helper::load_hdprm_fit_settings("t1", i, "u", "mip", particle.Data(), mip_settings);
        ana_helper::MipFitState mip_fit_state;
        result = ana_helper::adc_fit(h_t1_adc[0][i], c_t1, nth_pad, 1,
            has_mip_settings ? &mip_settings : nullptr, has_mip_settings ? &mip_fit_state : nullptr);
        adc_up.push_back(result);
        nth_pad++;
    }
    c_t1->Print(pdf_path);
    c_t1->Print(pdf_path + "]"); // end
    delete c_t1;

    // +-------+
    // | Write |
    // +-------+
    TTree* tree = new TTree("tree", "");
    Int_t ch;
    std::vector<Double_t> adc_p0_val, adc_p1_val, tdc_p0_val; 
    std::vector<Double_t> adc_p0_err, adc_p1_err, tdc_p0_err; 
    std::vector<Int_t> adc_ped_fit_status, adc_ped_fit_valid, adc_ped_fit_covariance_status;
    std::vector<std::string> adc_ped_fit_method;
    std::vector<Int_t> adc_mip_fit_status, adc_mip_fit_valid, adc_mip_fit_covariance_status;
    std::vector<std::string> adc_mip_fit_method;
    std::vector<Int_t> tdc_fit_status, tdc_fit_valid, tdc_fit_covariance_status;
    std::vector<std::string> tdc_fit_method;
    tree->Branch("ch", &ch, "ch/I");
    tree->Branch("adc_p0_val", &adc_p0_val);
    tree->Branch("adc_p1_val", &adc_p1_val);
    tree->Branch("tdc_p0_val", &tdc_p0_val);
    tree->Branch("adc_p0_err", &adc_p0_err);
    tree->Branch("adc_p1_err", &adc_p1_err);
    tree->Branch("tdc_p0_err", &tdc_p0_err);
    tree->Branch("adc_ped_fit_status", &adc_ped_fit_status);
    tree->Branch("adc_ped_fit_valid", &adc_ped_fit_valid);
    tree->Branch("adc_ped_fit_method", &adc_ped_fit_method);
    tree->Branch("adc_ped_fit_covariance_status", &adc_ped_fit_covariance_status);
    tree->Branch("adc_mip_fit_status", &adc_mip_fit_status);
    tree->Branch("adc_mip_fit_valid", &adc_mip_fit_valid);
    tree->Branch("adc_mip_fit_method", &adc_mip_fit_method);
    tree->Branch("adc_mip_fit_covariance_status", &adc_mip_fit_covariance_status);
    tree->Branch("tdc_fit_status", &tdc_fit_status);
    tree->Branch("tdc_fit_valid", &tdc_fit_valid);
    tree->Branch("tdc_fit_method", &tdc_fit_method);
    tree->Branch("tdc_fit_covariance_status", &tdc_fit_covariance_status);
    
    for (Int_t i = 0; i < conf.num_of_ch.at("t1"); i++) {
        ch = i;
        adc_p0_val.clear(); adc_p1_val.clear(); tdc_p0_val.clear();
        adc_p0_err.clear(); adc_p1_err.clear(); tdc_p0_err.clear();
        adc_ped_fit_status.clear(); adc_ped_fit_valid.clear(); adc_ped_fit_method.clear(); adc_ped_fit_covariance_status.clear();
        adc_mip_fit_status.clear(); adc_mip_fit_valid.clear(); adc_mip_fit_method.clear(); adc_mip_fit_covariance_status.clear();
        tdc_fit_status.clear(); tdc_fit_valid.clear(); tdc_fit_method.clear(); tdc_fit_covariance_status.clear();

        // -- pedestal -----
        adc_p0_val.push_back(adc_up[i].par[1]);
        adc_p0_err.push_back(adc_up[i].err[1]);
        adc_ped_fit_status.push_back(adc_up[i].pedestal_fit_status);
        adc_ped_fit_valid.push_back(adc_up[i].pedestal_fit_valid);
        adc_ped_fit_method.push_back(adc_up[i].pedestal_fit_method);
        adc_ped_fit_covariance_status.push_back(adc_up[i].pedestal_covariance_status);
    
        // -- mip -----
        adc_p1_val.push_back(adc_up[i].par[4]);
        adc_p1_err.push_back(adc_up[i].err[4]);
        adc_mip_fit_status.push_back(adc_up[i].migrad_stats);
        adc_mip_fit_valid.push_back(adc_up[i].fit_valid);
        adc_mip_fit_method.push_back(adc_up[i].fit_method);
        adc_mip_fit_covariance_status.push_back(adc_up[i].covariance_status);

        // -- tdc -----
        tdc_p0_val.push_back(tdc_up[i].par[1]);
        tdc_p0_err.push_back(tdc_up[i].err[1]);
        tdc_fit_status.push_back(tdc_up[i].migrad_stats);
        tdc_fit_valid.push_back(tdc_up[i].fit_valid);
        tdc_fit_method.push_back(tdc_up[i].fit_method);
        tdc_fit_covariance_status.push_back(tdc_up[i].covariance_status);
    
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

    conf.detector = "t1";
    analyze(path, particle);
    return 0;
}
