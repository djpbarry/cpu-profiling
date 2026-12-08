// Self-test for profiling/stitch_setup.py (WP2): two cheap run() calls to time.
// Generate the timed copy with stitch_setup.py, run it through Fiji, and check
// that stages/ gets two "collect_garbage" rows and runinfo/ gets the Java/ImageJ
// rows. See CLAUDE.md ("Stage timing").

macro "timing_selftest" {
	setBatchMode(true);
	run("Collect Garbage");
	run("Collect Garbage");
	setBatchMode(false);
}
