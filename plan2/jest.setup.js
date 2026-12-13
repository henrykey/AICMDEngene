require('@testing-library/jest-dom');

// JSDOM does not implement scrolling; rendered scrolling is checked in browser tests.
Element.prototype.scrollIntoView = jest.fn();
