# UUI Py changelog

## 1.0.0.8
- Debian-style persistence (Debian Live, Kali, Clonezilla, LMDE and others) gets the same free size slider as Ubuntu-style persistence; it was fixed at 8, 16 or 32 GB. On Windows it's now created at exactly the size you pick, using mke2fs from e2fsprogs 1.47.4.
- Persistence files stay mountable by older live distros (kernels before 5.15), on Windows and Linux.
- Windows To Go uses Windows' own DISM only (every edition of Windows 8 and later has it); the bundled wimlib is gone.
- Removed the 8/16/32 GB persistence images, which UUI no longer needs.

## 1.0.0.7
- Manage Installed: sort by name, category or newest, and search by name or folder.
- Checks for a new version at startup; "Check for Updates" in About (startup check can be turned off).
- Errors UUI carries on from (a drive unplugged mid-scan, a busy file) are now noted in `errors.log` next to UUI's settings.
- Eject (Windows) works like "Safely Remove Hardware": it now also works for USB drives Windows shows as "Local Disk", checks that the drive really went away, and says what's blocking it when Windows refuses.
- Fixed (Windows): reinstalling PendriveLinux OS over an existing OS partition could fail with "WriteFile failed: Incorrect function". UUI now waits for Windows to pick up the new partition, and if Windows still refuses the write, tells you to unplug and replug the drive.
- Fixed (Windows): Ubuntu-style persistence files (casper-rw, writable) weren't formatted as ext4, because two files mke2fs needs (cygwin1.dll, cyggcc_s-1.dll) were missing.
- Quicker Windows builds; Linux builds can't print a "pkg_resources is deprecated" warning at startup.

## 1.0.0.6
- Disks holding Windows, Linux or macOS, and the disk the computer is running from, are hidden from the drive list. Put an `ALLOWERASE` file on a disk to list it anyway.
- All disks are listed on Linux, including NVMe drives in USB enclosures.
- The typed confirmation for risky erases is now the word ERASE.
- Asks for administrator / root rights once at startup, like YUMI.
- Copies are flushed to the drive as they go, so the speed shown is real and the final flush is quick.
- More reliable drag and drop on Linux.
- Refresh icon next to the drive picker; faster drive scans on Windows; a prepared drive no longer shows as "not set up" now and then.
- The details log is always shown; Add Multiple fits the window.
- Windows-on-VHD supports split images; Windows X-Lite and Phoenix LiteOS are recognized anywhere in the file name.
- Windows: the VHD being installed, and Windows disks during heavy disk activity, no longer appear in the drive list.

## 1.0.0.5
- Before erasing, UUI names any installed system, encryption or disk image it finds on the drive.
- Fixed (Windows): writing to the wrong partition after Prepare; a blank drive made every drive look unformatted; a CD/DVD drive mistaken for Disk 0.
- UUI checks the drive is still the one you picked before every write.
- Drag and drop ISO, IMG and VHD(x) files onto the Install or Add Multiple tab.
- Add Multiple copies one file at a time, in order, checks free space first and shows time left.
- Fixed: unknown ISOs were detected as a Windows 11 installer. Alpine Linux added.
- Stopped downloads can be resumed. What's installed is read from the drive itself.
- Erase warnings name the whole disk and its partitions; shorter window.

## 1.0.0.4
- Prepare, Wipe Disk and OS Image check the drive's identity again just before writing.
- New Prepare / Update window (filesystem, reserved space, Secure Boot).
- Wipe Disk is a button with a confirmation window.
- Status chip, result card with next steps, elapsed time and plain-words progress.
- One job at a time; every queue row has its own Stop.
- New rounded button style; UUIDRV lock file on prepared drives.

## 1.0.0.3
- OS Image tab: install PendriveLinux OS onto the drive, with a choice of what boots first.
- Protection for the running system's drive and drives holding an OS image.
- Queue line under the progress bar; copies check free space and show speed and time left.
- Settings moved to your local app data folder; portable mode is opt-in.

## 1.0.0.1 – 1.0.0.2
- Ventoy 1.1.18, using Ventoy's own release files; spinner during drive detection; settings saved between runs.
