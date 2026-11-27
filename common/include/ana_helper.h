#ifndef ANA_HELPER_
#define ANA_HELPER_

#include <vector>
#include <unordered_map>
#include <string>
#include <iostream>
#include <fstream>
#include <utility>
#include <tuple>
#include <algorithm>

// ROOTヘッダー
#include <Rtypes.h>
#include <TCanvas.h>
#include <TGTab.h>
#include <TRootEmbeddedCanvas.h>
#include <TH1.h>
#include <TH2.h>
#include <TF1.h>
#include <TMath.h>
#include <Math/RootFinder.h>
#include <Math/Functor.h>
#include <TLine.h>
#include <TBox.h>
#include <TROOT.h>
#include <TLatex.h>
#include <TProfile.h>
#include <TRandom3.h>
#include <TKDE.h>
#include <TGraph.h> 

#include "config.h"
#include "params.h"
#include "mip_fit.h"

// raw と trig をペアで管理する構造体
struct HistPair {
    TH1D* raw;  // raw histogram
    TH1D* trig; // trigged histogram

    HistPair(const TString& object_name, const TString& title, Int_t bins, Double_t range_min, Double_t range_max) {
        raw  = new TH1D(object_name+"_raw",  title, bins, range_min, range_max);
        trig = new TH1D(object_name+"_trig", title, bins, range_min, range_max);
    }

    // // デストラクタでメモリを解放 (これをするとグラフが消えてしまう。ちゃんと動作はするので、グラフ化しないんだったらOK)
    // ~HistPair() {
    //     delete raw;
    //     delete trig;
    // }
};

// raw と trig をペアで管理する構造体
struct HistPair2D {
    TH2D* raw;  // raw histogram
    TH2D* trig; // trigged histogram

    HistPair2D(const TString& object_name, const TString& title, Int_t bins1, Double_t range_min1, Double_t range_max1, Int_t bins2, Double_t range_min2, Double_t range_max2) {
        raw  = new TH2D(object_name+"_raw",  title, bins1, range_min1, range_max1, bins2, range_min2, range_max2);
        trig = new TH2D(object_name+"_trig", title, bins1, range_min1, range_max1, bins2, range_min2, range_max2);
    }

    // // デストラクタでメモリを解放 (これをするとグラフが消えてしまう。ちゃんと動作はするので、グラフ化しないんだったらOK)
    // ~HistPair() {
    //     delete raw;
    //     delete trig;
    // }
};

namespace ana_helper {
    TString get_run_dir(const TString& base_dir, Int_t run_num);
    TString get_img_dir(const TString& base_output_dir, Int_t run_num);
    TString get_root_dir(const TString& base_output_dir, Int_t run_num);
    TString get_scratch_dir(const TString& base_output_dir, Int_t run_num);

    // Run-local HDPRM MIP left overrides (env E72_FIT_OVERRIDE = text file
    // with lines "key value", key like bh2-6-u). Missing file → no override.
    void load_fit_override_file();
    Double_t hdprm_mip_left_override(const std::string& key, Double_t fallback);

    TCanvas* add_tab(TGTab *tab, const char* tabName);

    // -- hodo -----
    void set_tdc_search_range(TH1D *h);
    FitResult tdc_fit(TH1D *h, TCanvas *c, Int_t n_c,
                      const MipFitSettings* settings = nullptr, MipFitState* fit_state = nullptr);
    FitResult kvc_tdc_fit(TH1D *h, TCanvas *c, Int_t n_c,
                          const MipFitSettings* settings = nullptr, MipFitState* fit_state = nullptr); // additional[0] = 1 fitted, 0 low statistics
    FitResult adc_fit(TH1D *h, TCanvas *c, Int_t n_c, Int_t n_rebin = 1,
                      const MipFitSettings* settings = nullptr, MipFitState* mip_state = nullptr,
                      MipFitState* preview_state = nullptr);
    FitResult htof_adc_fit(TH1D *h_raw, TH1D *h_selected, TCanvas *c, Int_t n_c, Int_t n_rebin = 0,
                           const std::string& hint_key = "", Int_t run_num = -1); // n_rebin <= 0: automatic; hint_key: param::htof_adc_fit_hint; run_num < 0: conf.run_num
    FitResult htof_adc_fit_weak(TH1D *h_cond, const FitResult& base, Double_t strong_unit,
                                TCanvas *c, Int_t n_c, Double_t min_hump_frac = 0.5,
                                const std::string& hint_key = ""); // beam-window weak side; hint_key: param::htof_adc_fit_weak_hint
    // ref/fix_mask: parameters of ref whose bit is set in fix_mask (bit i -> p_i) are fixed
    // dense_ratio: fit-range threshold (band content relative to the densest slice)
    FitResult htof_phc_fit(TH2D *h, TCanvas *c, Int_t n_c, const FitResult *ref = nullptr, Int_t fix_mask = 0,
                           Double_t dense_ratio = 0.10);
    FitResult pedestal_fit(TH1D *h, TCanvas *c, Int_t n_c,
                           const MipFitSettings* settings = nullptr, MipFitState* fit_state = nullptr);
    FitResult pedestal_mode(TH1D *h, TCanvas *c, Int_t n_c); // smoothed maximum, no fit
    FitResult bht_tot_fit(TH1D *h, TCanvas *c, Int_t n_c,
                          const MipFitSettings* settings = nullptr, MipFitState* fit_state = nullptr);
    FitResult t0_offset_fit(TH1D *h, TCanvas *c, Int_t n_c,
                            const MipFitSettings* settings = nullptr, MipFitState* fit_state = nullptr);
    std::pair<Double_t, Double_t> find_phc_range(TH1D* h, Double_t ratio);
    FitResult phc_fit(TH2D *h, TCanvas *c, Int_t n_c);
    void write_phc_tree(const std::vector<std::vector<FitResult>>& sides, TFile* fout);

    // -- dcana -----
    FitResult dc_tdc_fit(TH1D *h, TCanvas *c, Int_t n_c);
    TGraph* make_drift_function(TH1D *h, TCanvas *c, Int_t n_c, Int_t plane,
                                const char* wire_range_suffix = nullptr);
    FitResult residual_fit(TH1D *h, TCanvas *c, Int_t n_c); // same as t0 offset fit
    // Fit reduced-χ² hist with horizontal scale s: f(x)=(A/s) f0(x/s; ν).
    // On success: par=[A,s], additional=[sqrt(s), ν, mean]. Fallback: s=mean.
    FitResult chi2_scale_fit(TH1D *h, TCanvas *c, Int_t n_c, Double_t nu);

    // -- opg -----
    std::vector<Int_t> get_kvc_info(Int_t run_number);
    Int_t get_kvc_segment(Int_t run_number);
    std::pair<Double_t, Double_t> get_user_param(const TString& key, Int_t run_num);
}

#endif  // ANA_HELPER_