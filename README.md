[![Python](https://img.shields.io/badge/dynamic/toml?url=https://raw.githubusercontent.com/FrancisCrickInstitute/brainsaw-data-processing/main/pixi.toml&query=$.dependencies.python&label=python&color=blue&logo=python&logoColor=white)](https://www.python.org/) ![Commit activity](https://img.shields.io/github/commit-activity/y/FrancisCrickInstitute/brainsaw-data-processing?style=plastic) ![GitHub](https://img.shields.io/github/license/FrancisCrickInstitute/brainsaw-data-processing?color=green&style=plastic) [![Built with Pixi](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/prefix-dev/pixi/main/assets/badge/v0.json)](https://pixi.sh)

# Pipeline for Stitching BrainSaw Images on HPC

This is a set of scripts to process and stitch individual brainsaw tiles into fused sections. Processing occurs in parallel, so should be much faster than running on a local workstations.

## 1. Prerequisites

You'll need to first install the following in order to run the scripts in this repository.

### 1.1 Download this Repository

There are two different approaches to downloading a git repository:
1. Click the green `Code` dropdown menu above and click `Download ZIP`. Extract the files in the ZIP file to a location in your HPC filesystem - this is where you will run the scripts from.
2. If you are familiar with git, you can just clone the repo. Doing this in a HPC environment should be straightforward using the following commands to first load git and then clone this repository:
    ```shell
    ml git
    git clone git@github.com:FrancisCrickInstitute/brainsaw-data-processing.git
    ```

### 1.2 FIJI

We're going to use a [FIJI](https://fiji.sc/) plugin called [BigStitcher](https://imagej.net/plugins/bigstitcher/) to the stitching, so you will need to install your own version of FIJI - instructions on how to do so are [here](https://franciscrickinstitute.github.io/Image-Analysis-Group/software_instructions/Fiji/).

### 1.3 BigStitcher

Once FIJI is installed, adding new plugins should be very straightforward - instructions on how to install BigStitcher are [here](https://imagej.net/plugins/bigstitcher/#download).

### 1.4 Set up Python Environment

You may have previously used tools such as [pip](https://pip.pypa.io) or [conda](https://docs.conda.io) to set up and manage Python environments. We now recommend [pixi](https://pixi.prefix.dev/) for these tasks - built on top of tools like pip and conda, it is much, much faster than either. Everything you need to set up the environment with pixi is contained the in the [pixi.toml](./pixi.toml) file in this repo. Use the following commands to set up the necessary python environment on HPC, where `path_to_this_repo` is the folder where you downloaded the files in this repository:
```shell
cd <path_to_this_repo>
ml pixi
pixi install
```
## 2. Run Stitching

You now have everything ready to stitch and fuse your images. The scripts in this repo perform two tasks:
1. *Temporary file conversion:* The raw TIF files from the BrainSaw are currently lacking critical metadata. This will hopefully not be the case in the future, but for now, in order to use BigStitcher, we need to load each of the raw TIF files, add the necessary metadata, and then resave the files. This is all handled automatically, but you need to specify a temporary location for the converted files to be stored. Stage positions are read from a `tilePositions.csv` file in each input section directory, which is generated automatically from `tilePositions.mat` if it isn't already present. If you supply `tilePositions.csv` yourself, it must have no header row - columns are read positionally. Input subdirectories with no `.tif` tiles (e.g. non-section folders like an `averageDir`) are skipped automatically.
2. *Tile stitching:* BigStitcher is run on the converted files and produces a fused output for each section. Example outputs can be found in the [output-test](./output-test) folder.

> [!IMPORTANT]
> Scripts must be executed from within the directory containing this repository.

> [!TIP]
> `submit_all_jobs.sh` is resumable. If a section's fused output already exists, that section is skipped entirely; otherwise only the tiles that haven't been converted yet are (re)submitted. So if a run fails partway through (e.g. an out-of-memory kill during stitching), just resubmit the same command and only the incomplete work will be repeated. This resume behaviour only applies to default (unfiltered) runs - passing `-f` always reprocesses exactly the tiles you specify.

To start the stitching process, using the demo data in this repo as an example, run the [submit_all_jobs.sh](./submit_all_jobs.sh) as follows:
```shell
cd <path_to_this_repo>
./submit_all_jobs.sh -i <input_base_dir> -c <converted_base_dir> -s <stitched_base_dir> -j <fiji_path> [-l label_filter] [-f array_indices] [-n section_indices] [-x] [-p profile_dir]
```
where each parameter specifies the following:

| Parameter Flag | Parameter Description |
| -------------- | --------------------- |
| -i | Input base directory (required) |
| -c | Converted files base directory (required) |
| -s | Stitched output base directory (required) |
| -j | Path to FIJI executable, ImageJ-linux64 (required) |
| -l | Only process input subdirectories containing this text (optional, e.g. 'CrickSaw') |
| -f | File indices to process (optional, e.g. '246,247,248') |
| -n | Section indices to process (optional, e.g. '1,3,5') |
| -x | Delete converted files after successful stitching (optional) |
| -p | Profiling output directory (optional, profiling fork only). Records the time, CPU, memory, I/O and data sizes of each step there; merge the records with `python3 profiling/collect_steps.py <profile_dir>`. Must not be inside the input directory. |

For example:
```shell
# Full run with cleanup
./submit_all_jobs.sh -i /input -c /converted -s /stitched -j ../Fiji.app/ImageJ-linux64 -x

# Specific tiles and sections, no cleanup
./submit_all_jobs.sh -i /input -c /converted -s /stitched -j ../Fiji.app/ImageJ-linux64 -f "246,247,248" -n "1,3,5"
```
