// Check that a Fiji install can run Run_BigStitcher.ijm: prints the ImageJ
// version and which plugin class each BigStitcher command resolves to.
// Expect net.preibisch.* classes; spim.fiji.* means an old SPIM_Registration
// jar is shadowing BigStitcher, and "MISSING" means it isn't installed.
//
// Usage: <fiji launcher> --headless -macro profiling/check_fiji.ijm

print("ImageJ " + getVersion());
List.setCommands;
commands = newArray("Define Multi-View Dataset", "Calculate pairwise shifts ...",
                    "Filter pairwise shifts ...", "Optimize globally and apply shifts ...",
                    "Image Fusion");
for (i = 0; i < commands.length; i++) {
    cls = List.get(commands[i]);
    if (cls == "") cls = "MISSING";
    print("CHECK_FIJI," + commands[i] + "," + cls);
}
