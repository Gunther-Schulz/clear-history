# Maintainer: Gunther Schulz <https://github.com/Gunther-Schulz>
pkgname=clear-history
pkgver=0.1.0
pkgrel=1
pkgdesc="Clear GNOME desktop traces on request: recent files, thumbnails, clipboard, notifications, trash, AI chat logs - per item, per time range"
arch=('any')
url="https://github.com/Gunther-Schulz/clear-history"
license=('GPL-2.0-or-later')
depends=('python' 'python-gobject' 'gtk4' 'libadwaita' 'glib2' 'wl-clipboard')
optdepends=('localsearch: clearing the search index')
source=("https://github.com/Gunther-Schulz/clear-history/archive/refs/tags/v${pkgver}.tar.gz")
sha256sums=('404b8de697cea6fb14a74b18d3d138e5c866be3ed3539462451545f677257d0a')

check() {
  cd "$srcdir/clear-history-${pkgver}"
  python3 -m unittest discover -s tests
}

package() {
  cd "$srcdir/clear-history-${pkgver}"
  install -Dm644 clear_history/*.py -t "$pkgdir/usr/lib/clear-history/clear_history/"
  install -Dm755 clear-history "$pkgdir/usr/bin/clear-history"
  install -Dm644 data/io.github.gunther_schulz.ClearHistory.desktop -t "$pkgdir/usr/share/applications/"
  install -Dm644 data/io.github.gunther_schulz.ClearHistory.svg -t "$pkgdir/usr/share/icons/hicolor/scalable/apps/"
  install -Dm644 README.md -t "$pkgdir/usr/share/doc/$pkgname/"
  install -Dm644 LICENSE -t "$pkgdir/usr/share/licenses/$pkgname/"
}
