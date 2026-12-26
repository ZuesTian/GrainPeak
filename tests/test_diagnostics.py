import math
import sys
from pathlib import Path
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from webapp import app, _FIT_SLOT
from fit_diagnostics import _profile, percentiles, scores, FAMILIES
from peaks import pseudo_voigt, skew_normal_peak


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.x = np.linspace(1., 11., 200)
        self.peak = np.exp(-.5*((self.x-4)/.49)**2)

    def fit(self, y, **opts):
        text = "\n".join(f"{x} {value}" for x, value in zip(self.x, y))
        return self.client.post("/api/fit", json={"text": text, "criterion": "bic", "max_peaks": 2, **opts})

    def test_analytic_profiles_and_jacobians_match_existing_models(self):
        t = np.linspace(0.,1.,75)
        for key,(_,size,mixture,_) in FAMILIES.items():
            p = np.array([.8, .42, .1, .35][:size] + [.15])
            y, jac = _profile(t,p,key)
            np.testing.assert_allclose(y, mixture(t,*p[:-1])+p[-1], atol=1e-12)
            for j,step in enumerate(np.eye(len(p))*1e-6):
                central = (_profile(t,p+step,key)[0]-_profile(t,p-step,key)[0])/2e-6
                np.testing.assert_allclose(jac[:,j], central, rtol=2e-6, atol=1e-8)

    def test_information_criteria_count_intercept_and_variance(self):
        self.assertIsNone(scores(2,6,5)["aicc"])
        result = scores(5,50,5)
        self.assertAlmostEqual(result["aicc"], 50*math.log(.1)+10+60/44)
        self.assertAlmostEqual(result["bic"], 50*math.log(.1)+5*math.log(50))

    def test_two_gaussians_and_weak_peak_control(self):
        y = self.peak+.8*np.exp(-.5*((self.x-8)/.62)**2)+.05
        data = self.fit(y).json
        self.assertEqual(data["model_key"], "gaussian")
        self.assertEqual(data["selection"]["selected"]["k"], 8)
        self.assertEqual(len(data["selection"]["candidates"]), 6)
        np.testing.assert_allclose([p["center"] for p in data["peaks"]], [4,8], atol=.001)
        self.assertAlmostEqual(sum(p["area_ratio"] for p in data["peaks"]), 100)
        self.assertEqual(len(data["residual"]["x"]), len(y))
        self.assertLess(np.max(np.abs(data["residual"]["y"])), 1e-6)
        weak = self.fit(.05+self.peak+.00016*np.exp(-.5*((self.x-8)/.49)**2), max_peaks=3).json
        self.assertEqual(len(weak["peaks"]), 1)
        self.assertTrue(any("弱峰面积低于阈值" in c["reasons"] for c in weak["selection"]["candidates"]))

    def test_pseudo_voigt_and_skew_normal_selected(self):
        for name, y in [("pseudo_voigt", pseudo_voigt(self.x, .85, 6., 1.2, .75)),
                        ("skew_normal", skew_normal_peak(self.x, 1.2, 5., .84, 3.))]:
            data = self.fit(y+.25, max_peaks=1).json
            self.assertEqual(data["model_key"], name)
            self.assertAlmostEqual(data["baseline"], .25, places=4)
            self.assertEqual(data["selection"]["selected"]["k"], 6)

    def test_noise_and_flat_signal_do_not_force_peaks(self):
        for criterion in ["aicc","bic"]:
            for y in [np.ones(len(self.x)), np.random.default_rng(191).normal(2,.5,len(self.x))]:
                response = self.fit(y, criterion=criterion)
                self.assertEqual(response.status_code, 422)
                self.assertIn("error", response.json)

    def test_bootstrap_intervals_and_cache_settings(self):
        y = .12+self.peak+np.random.default_rng(112).normal(0,.012,len(self.x))
        result = self.fit(y, criterion="aicc", max_peaks=1, bootstrap=100).json
        self.assertTrue(result["selection"]["bootstrap"]["available"])
        peak = result["peaks"][0]
        for key in ("center","area","width"):
            lo,hi = peak["ci"][key]
            self.assertLess(lo,peak[key])
            self.assertGreater(hi,peak[key])
        self.assertTrue(self.fit(y,criterion="aicc",max_peaks=1,bootstrap=100).json["cache_hit"])
        self.assertIsNone(self.fit(y,criterion="aicc",max_peaks=1,bootstrap=0).json["peaks"][0]["ci"])

    def test_input_scales_and_explicit_distribution_basis(self):
        sources = self.client.get("/api/samples").json["files"]
        for source in sources:
            req = dict(**source,axis_mode="log10",model="gaussian",peak_count=2)
            self.assertIn("reason",self.client.post("/api/fit",json=req).json["distribution"])
            data = self.client.post("/api/fit",json={**req,"basis":"mass"}).json
            self.assertTrue(data["distribution"]["d10"] > 0)
            if source["source_axis"]=="log10":
                x = data["raw"]["x"]
            else:
                np.testing.assert_allclose(x, data["raw"]["x"], atol=1e-8)

    def test_density_integration_and_negative_controls(self):
        x=np.array([1.,2.,4.,11.])
        data=percentiles(x,np.ones(4),"density")
        np.testing.assert_allclose([data["d10"],data["d50"],data["d90"]],[2,6,10])
        self.assertAlmostEqual(data["span"], 8/6)
        self.assertAlmostEqual(percentiles(x,x-1,"density")["d50"], 1+10*math.sqrt(.5))
        self.assertAlmostEqual(percentiles(10**x,np.ones(4),"log_density")["d50"],1e6)
        for item in [percentiles(x,-x,"density"),percentiles(x*0,x,"mass")]:
            self.assertIn("reason",item)
        self.assertEqual(percentiles(x,np.array([.01,.2,.7,.09]),"mass")["d50"],4.)

    def test_compute_slot_and_invalid_settings(self):
        with _FIT_SLOT:
            busy=self.fit(self.peak)
            self.assertEqual(busy.status_code,503)
            self.assertIn("Retry-After",busy.headers)
            self.assertEqual(self.client.get("/health").status_code,200)
        for opts in [{"bootstrap":999},{"criterion":"unknown"},{"source_axis":[]},{"max_peaks":6},
                     {"min_share":-1},{"basis":"auto"},{"use_fixed_four":True}]:
            self.assertEqual(self.fit(self.peak,**opts).status_code,400)

    def test_resampling_and_candidate_limits(self):
        large="\n".join(f"{i+1} {i}" for i in range(2001))
        self.assertEqual(self.client.post("/api/fit",json={"criterion":"bic","text":large}).status_code,422)
        data = self.fit(self.peak, max_peaks=1).json
        self.assertTrue(any("上限" in message for message in data["selection"]["warnings"]))
