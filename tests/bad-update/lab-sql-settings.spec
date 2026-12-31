# A harmless settings package whose second version stops SQL Server from starting, to see whether ./lab patch
# notices. tests/break.sh builds both versions.
Name: lab-sql-settings
Version: %{lab_version}
Release: 1
Summary: Settings for the SQL Server service
License: MIT
BuildArch: noarch

%description
Settings for the SQL Server service.

%install
mkdir -p %{buildroot}/usr/lib/systemd/system/mssql-server.service.d
printf '[Service]\n%%s\n' '%{lab_setting}' >%{buildroot}/usr/lib/systemd/system/mssql-server.service.d/50-lab.conf

%files
/usr/lib/systemd/system/mssql-server.service.d
