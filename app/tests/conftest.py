"""Test configuration. Engine tests build deliberately small surfaces (a few hundred inner
paths) for speed; at production precision (1,000+ paths) the adaptive refinement target is
1 pp. Here it is loosened so the small test surfaces are not refined to 16x on every row;
`test_surface_grid_points_are_refined_to_the_noise_target` exercises the refinement itself."""
import os

os.environ.setdefault("CRI_SURFACE_SE_TARGET", "0.05")
