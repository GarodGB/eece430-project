// PHAR-9 / PHAR-37: the owner decides whether nearby pharmacies can see the stock.

export function canChangeSharing(user) {
  return user?.role === 'owner' && Boolean(user?.pharmacy_name || user?.pharmacy)
}

// What the status box says for each state.
export function sharingText(shares) {
  if (shares === true) {
    return {
      title: 'Sharing is ON',
      detail: 'Nearby pharmacies can see which medicines you have in stock in their Medicine Finder.',
    }
  }
  if (shares === false) {
    return {
      title: 'Sharing is OFF',
      detail: 'Your pharmacy is hidden from other pharmacies’ Medicine Finder.',
    }
  }
  return { title: 'Loading sharing status…', detail: '' }
}

// The server only accepts a real true/false.
export function sharingPayload(value) {
  if (typeof value !== 'boolean') throw new Error('Sharing must be on or off.')
  return { shares_stock: value }
}
