/*
 * Scigent.app/Contents/MacOS/Scigent -- the CFBundleExecutable.
 *
 * Embeds the bundled CPython (Resources/python, python-build-standalone ships libpython as a
 * dylib) and runs Resources/launcher/launch.py with our arguments, i.e. the same as
 *     Resources/python/bin/python3 -s -E Resources/launcher/launch.py "$@"
 * but *inside this process*. Why not exec python3 (what the old shell-script entry did): Cocoa
 * derives NSBundle.mainBundle from the executable path, so an exec'ed python3 is not "Scigent.app"
 * and the Dock, the menu bar (incl. "Quit Scigent", Cmd+Q) and notifications would read "Python".
 * Qt (the default --ui qt) then owns the main thread, as AppKit requires.
 *
 * sys.executable is set to the real interpreter (bin/python3), so anything that spawns
 * `sys.executable` (alembic, sandboxes, multiprocessing) runs Python, never this app again.
 *
 * Built by build_macos.sh with the Xcode command-line tools (clang); the libpython reference is
 * rewritten to @executable_path/../Resources/python/lib/... afterwards.
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void strip_last_component(char *path) {
    char *slash = strrchr(path, '/');
    if (slash && slash != path) *slash = '\0';
}

static int check(PyStatus status, PyConfig *config) {
    if (PyStatus_Exception(status)) {
        PyConfig_Clear(config);
        Py_ExitStatusException(status); /* prints the error, exits */
    }
    return 0;
}

int main(int argc, char **argv) {
    char exe[PATH_MAX], real[PATH_MAX], contents[PATH_MAX];
    char home[PATH_MAX], python[PATH_MAX], script[PATH_MAX];
    uint32_t size = sizeof exe;
    PyConfig config;
    char **pargv;
    int n = 0, i;

    if (_NSGetExecutablePath(exe, &size) != 0 || realpath(exe, real) == NULL) {
        fprintf(stderr, "Scigent: cannot resolve the executable path\n");
        return 1;
    }
    /* real = <...>/Scigent.app/Contents/MacOS/Scigent -> contents = <...>/Scigent.app/Contents */
    snprintf(contents, sizeof contents, "%s", real);
    strip_last_component(contents);
    strip_last_component(contents);
    snprintf(home, sizeof home, "%s/Resources/python", contents);
    snprintf(python, sizeof python, "%s/bin/python3", home);
    snprintf(script, sizeof script, "%s/Resources/launcher/launch.py", contents);

    pargv = calloc((size_t)argc + 1, sizeof(char *));
    if (pargv == NULL) return 1;
    pargv[n++] = script;
    for (i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) == 0) continue; /* Finder's process serial number (old macOS) */
        pargv[n++] = argv[i];
    }

    PyConfig_InitPythonConfig(&config);
    config.use_environment = 0;     /* -E: ignore PYTHONHOME/PYTHONPATH/... from the user's shell */
    config.user_site_directory = 0; /* -s */
    config.parse_argv = 0;          /* our arguments belong to launch.py, never to Python */
    check(PyConfig_SetBytesString(&config, &config.home, home), &config);
    check(PyConfig_SetBytesString(&config, &config.program_name, python), &config);
    check(PyConfig_SetBytesString(&config, &config.executable, python), &config);
    check(PyConfig_SetBytesString(&config, &config.run_filename, script), &config);
    check(PyConfig_SetBytesArgv(&config, n, pargv), &config);
    check(Py_InitializeFromConfig(&config), &config);
    PyConfig_Clear(&config);
    free(pargv);
    return Py_RunMain();
}
