# Gaussian process for two-route impact

The [model](../apps/optimizer/src/fault_discovery/gaussian_process.py)
estimates the probability of a breach in the next usable trial at each
requested [delay command](delay-space.md). A forecast does not count
as a discovery. Discovery requires an observed breach. The
[ranking policy](acquisition.md) uses the forecasts to order untried commands.

## Training evidence

Pass the final receipt from the [trial coordinator](guarded-trial.md)
and its independently verified archive replay to `Observation.from_trial`.
It checks the command, run and archive identities and returns no training
row for a control, an unconfirmed start, a run pending review, incomplete
recovery or a missing route score. Inconsistent receipts or labels raise
an error. Keep excluded attempts in the budget ledger.

Each accepted trial provides one response. For the two [client
deviations](client-scoring.md), use

$$
D = \max(D_{\mathrm{browse}}, D_{\mathrm{checkout}}), \qquad
y = \operatorname{asinh}(D).
$$

The transform preserves the sign and compresses the upper tail. The
boundary remains zero. For example, 100% failed requests on either
route give a deviation of 99 even without a latency percentile. A missing
route cannot be replaced with this value. Both operations contribute to
a single response and share the same measurement window.

## Covariance and noise

The input $u_j=d_j/1500$ uses delays in milliseconds in the full
registry order. The store has 11 axes. Filtering the candidate set
leaves these axes intact. The implementation derives their count from
`DelaySpace` and rejects a different registry, including a reordered one.

Use a zero prior mean, unit signal variance and the Matérn 5/2 covariance

$$
r^2=5\sum_j ((u_j-u'_j)/\ell_j)^2, \qquad
k(u,u')=(1+r+r^2/3)\exp(-r).
$$

Automatic relevance determination (ARD) allows one length scale per
axis. The default assigns 0.5 to each axis, so it is isotropic. The
parameters stay fixed when the posterior is updated. Two initial
observations cannot establish eleven separate relevance scales.

The default noise variance $\nu(x)=0.01$ corresponds to a standard
deviation of 0.1 in transformed units. `GPParameters.overrides` maps
individual commands to positive variances. A variance applies to one
trial. Independent observations at the same input share the latent
signal and receive separate diagonal noise terms. The default values
are test settings. Estimating noise requires independent repeated
trials under the same conditions.

## Prediction

Let $K$ be the training covariance matrix and $b$ the signal covariances
between training inputs and one candidate. Compute the lower Cholesky
factor and solve triangular systems.

$$
LL^\top = K+\operatorname{diag}(\nu_i+10^{-8}), \qquad
a=L^{-1}y, \quad q=L^{-1}b.
$$

$$
\mu=q^\top a,\qquad v_f=1-q^\top q,\qquad
v_{\mathrm{obs}}=v_f+\nu(x),\qquad
p=\Phi\left(\frac{\mu}{\sqrt{v_{\mathrm{obs}}}}\right).
$$

All moments are on the transformed scale. The latent variance measures
uncertainty about the underlying response. A future trial adds its own
noise once. The numerical stabilizer enters only the training matrix.
The implementation clips negative latent variances within $10^{-10}$
of zero. Larger errors, failed factorizations and nonfinite predictions
stop the calculation.

`predict` preserves candidate order and returns the mean, both
variances, the standardized score $z$ and the normal CDF probability.
Retaining $z$ allows later ranking in the tails. For $n$ observations
and $m$ candidates, the largest covariance blocks are $n\times n$
and $n\times m$. The calculation does not build an $m\times m$ matrix.

A Gaussian likelihood approximates a bounded, potentially asymmetric
response. The probabilities are conditional on usable measurements.
Selective capture loss and residual state between trials can bias them.
Numerical agreement alone cannot establish predictive calibration or
an advantage over another search policy.

## Run the tests

Use a virtual environment with standard CPython 3.12 through 3.14 on
Windows x64 or Linux x86_64 with glibc 2.27 or newer. From the repository
root, install the [locked wheels](../apps/optimizer/requirements.lock)
and run the optimizer suite.

```sh
python -m pip install --require-hashes --only-binary=:all: -r apps/optimizer/requirements.lock
export PYTHONPATH=apps/optimizer/src OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
python -B -m unittest discover -s apps/optimizer/tests -v
```

In PowerShell use `$env:PYTHONPATH = "apps/optimizer/src"`,
`$env:OPENBLAS_NUM_THREADS = "1"` and `$env:OMP_NUM_THREADS = "1"`
in place of the export line.

The [reference check](../apps/optimizer/tests/test_gp_reference.py)
computes scalar distances and covariances, solves the general linear
system by LU factorization and uses the complementary error function
for probabilities. It checks all four quantities at every command
with an absolute tolerance of $10^{-10}$. It covers the store grid,
a three-target registry, unequal scales and command-specific noise.
[Analytic tests](../apps/optimizer/tests/test_gaussian_process.py)
also check repeated observations, invalid evidence and numerical errors.
